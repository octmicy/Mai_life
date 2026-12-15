from __future__ import annotations

import asyncio
import copy
import math
import random
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from Mai_life.config import MaiLifeSettings, UserProfile
from Mai_life.core.llm_service import LLMService
from Mai_life.core.storage import LifeStore
from Mai_life.life.life_state import LifeStateEngine
from Mai_life.life.rest_gate import RestGate
from Mai_life.life.schedule_service import ScheduleService
from Mai_life.messaging.message_pipeline import classify_intent, media_types


class DummyLogger:
    def __getattr__(self, name): return lambda *args, **kwargs: None


class _Ctx:
    """最小 ctx：只带 logger 与可注入的 llm 替身。"""

    def __init__(self, llm=None, logger=None):
        self.llm = llm
        self.logger = logger if logger is not None else DummyLogger()


class _RecordingLogger:
    def __init__(self): self.lines: list[str] = []
    def _log(self, text): self.lines.append(str(text))
    def info(self, text, *a, **k): self._log(text)
    def warning(self, text, *a, **k): self._log(text)
    def error(self, text, *a, **k): self._log(text)
    def debug(self, text, *a, **k): self._log(text)


class DummyLLM:
    def task_available(self,kind): return False
    async def generate(self, *args, **kwargs): return ""
    async def generate_json(self, prompt, system, fallback, max_tokens=0, **kwargs): return fallback


class GateLLM(DummyLLM):
    def __init__(self,result):self.result=result
    def task_available(self,kind):return kind=="rest_wakeup"
    async def generate_json(self,*args,**kwargs):return dict(self.result)


class StoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.store=LifeStore(self.tmp.name); await self.store.initialize()
    async def asyncTearDown(self):
        await self.store.close(); self.tmp.cleanup()
    async def test_schema_is_idempotent_and_users_are_isolated(self):
        await self.store.initialize()
        await self.store.sync_users([UserProfile(user_id="1",initial_temperature=30),UserProfile(user_id="2",initial_temperature=70)])
        self.assertEqual((await self.store.get_user("1"))["temperature"],30)
        self.assertEqual((await self.store.get_user("2"))["temperature"],70)
        now=time.time(); await self.store.record_interaction("1","hello",now,12)
        self.assertGreater((await self.store.get_user("1"))["last_user_message_at"],0)
        self.assertEqual((await self.store.get_user("2"))["last_user_message_at"],0)

    async def test_batch_active_hours_and_rest_backlogs_return_per_user_dicts(self):
        await self.store.sync_users([UserProfile(user_id="1"),UserProfile(user_id="2")])
        now=time.time(); await self.store.record_interaction("1","第一条",now,9)
        await self.store.record_interaction("1","第二条",now+1,9)
        await self.store.record_interaction("2","第三条",now+2,21)
        since=now-60
        active=await self.store.active_hours_batch(["1","2","3"],since)
        self.assertEqual(active["1"],{9:2})
        self.assertEqual(active["2"],{21:1})
        self.assertEqual(active["3"],{})
        self.assertEqual(active,{key:await self.store.active_hours(key,since) for key in ("1","2","3")})
        await self.store.add_rest_backlog("1","积压一",now)
        await self.store.add_rest_backlog("1","积压二",now+1)
        await self.store.add_rest_backlog("2","积压三",now+2)
        await self.store.add_rest_backlog("2","积压四",now+3)
        await self.store.add_rest_backlog("2","积压五",now+4)
        await self.store.add_rest_backlog("2","积压六",now+5)
        backlogs=await self.store.peek_rest_backlogs_batch(["1","2","3"])
        self.assertEqual(backlogs["1"],["积压一","积压二"])
        # 单次注入上限为 5 条（深夜连续被拦的消息尽量一次带过）。
        self.assertEqual(backlogs["2"],["积压三","积压四","积压五","积压六"])
        self.assertEqual(len(backlogs["2"]),4)
        self.assertEqual(backlogs["3"],[])
        self.assertEqual(backlogs["2"],await self.store.peek_rest_backlogs("2"))

    async def test_batch_scenes_by_framework_ids_keep_missing_entries(self):
        now=time.time()
        self.store.conn.executemany(
            "INSERT INTO daily_framework(id,day,start_minute,end_minute,kind,summary,location,energy_load,shareability) VALUES(?,?,?,?,?,?,?,?,?)",
            [("f1","2026-07-13",600,900,"daily","上午框架","家里",0.5,0.6),
             ("f2","2026-07-13",900,1200,"daily","下午框架","公司",0.4,0.5)],
        )
        self.store.conn.executemany(
            "INSERT INTO detailed_scenes(framework_id,scene,state_deltas,created_at) VALUES(?,?,?,?)",
            [("f1","切番茄","{\"energy\":-5}",now),
             ("f2","写代码","{\"energy\":-6,\"mood_valence\":0.2}",now)],
        )
        self.store.conn.commit()
        scenes=await self.store.get_scenes_by_framework_ids(["f1","f2","missing"])
        self.assertEqual(set(scenes),{"f1","f2","missing"})
        self.assertEqual(scenes["f1"]["scene"],"切番茄")
        self.assertEqual(scenes["f1"]["state_deltas"],{"energy":-5})
        self.assertEqual(scenes["f2"]["state_deltas"],{"energy":-6,"mood_valence":0.2})
        self.assertEqual(scenes["missing"],{})
        self.assertEqual(scenes["f1"]["scene"],(await self.store.get_scene("f1"))["scene"])

    async def test_role_defaults_resolve_to_per_user_quota(self):
        await self.store.sync_users([
            UserProfile(user_id="1",role="owner",daily_proactive_max=2),
            UserProfile(user_id="2",role="friend",daily_proactive_max=1),
        ])
        self.assertEqual((await self.store.get_user("1"))["daily_proactive_max"],2)
        self.assertEqual((await self.store.get_user("2"))["daily_proactive_max"],1)
    async def test_relationship_daily_delta_is_bounded(self):
        await self.store.sync_users([UserProfile(user_id="1",initial_temperature=30)])
        start=time.time()-86400; end=start+86400
        for index in range(6):await self.store.record_interaction("1",f"msg-{index}",start+index+10,12)
        await self.store.update_relationships("2026-07-10",start,end,time.time())
        self.assertEqual((await self.store.get_user("1"))["temperature"],31.0)

    async def test_relationship_decay_is_settled_by_each_missed_day(self):
        tz=timezone(timedelta(hours=8)); interacted=datetime(2026,7,1,12,0,tzinfo=tz)
        await self.store.sync_users([UserProfile(user_id="1",initial_temperature=30),
                                     UserProfile(user_id="2",initial_temperature=10)])
        await self.store.record_interaction("1","最后一次互动",interacted.timestamp(),12)
        await self.store.record_interaction("2","低温度用户互动",interacted.timestamp(),12)
        for offset in range(1,10):
            day=interacted.date()+timedelta(days=offset)
            start=datetime.combine(day,datetime.min.time(),tzinfo=tz); end=start+timedelta(days=1)
            await self.store.update_relationships(day.isoformat(),start.timestamp(),end.timestamp(),end.timestamp())
        # 沉默衰减 -0.4/天 × 9 天，30 分用户停在 10 分地板（-0.25→-0.4 的强化）。
        self.assertAlmostEqual((await self.store.get_user("1"))["temperature"],28.8)
        self.assertEqual((await self.store.get_user("2"))["temperature"],10.0)

    async def test_friend_temperature_caps_at_80(self):
        # v1.24.8：friend 增益到 80 封顶（79+1.0 触顶）；存量超 80 的 friend 由下一次结算自动钳回。
        await self.store.sync_users([UserProfile(user_id="1",initial_temperature=79),
                                     UserProfile(user_id="2",initial_temperature=92)])
        start=time.time()-86400; end=start+86400
        for index in range(6):await self.store.record_interaction("1",f"msg-{index}",start+index+10,12)
        await self.store.update_relationships("2026-07-10",start,end,time.time())
        self.assertAlmostEqual((await self.store.get_user("1"))["temperature"],80.0)
        self.assertAlmostEqual((await self.store.get_user("2"))["temperature"],80.0)

    async def test_owner_temperature_ignores_friend_cap(self):
        await self.store.sync_users([UserProfile(user_id="1",role="owner",initial_temperature=95)])
        await self.store.update_relationships("2026-07-10",time.time()-86400,time.time(),time.time())
        self.assertAlmostEqual((await self.store.get_user("1"))["temperature"],95.0)

    async def test_passive_reply_confirmation_does_not_open_write_transaction(self):
        journal=self.store.path.with_name(self.store.path.name+"-journal")
        self.assertFalse(await self.store.mark_pending_sent("no-pending-stream",time.time()))
        self.assertFalse(journal.exists())

    async def test_pending_only_counts_after_replyer_confirmation(self):
        await self.store.sync_users([UserProfile(user_id="1")]); await self.store.set_user_stream("1","s1")
        now=time.time(); await self.store.add_proactive_pending("e1","1","o1","s1",now,now+120)
        self.assertEqual((await self.store.get_user("1"))["proactive_count"],0)
        self.assertTrue(await self.store.mark_pending_sent("s1",now+1))
        self.assertEqual((await self.store.get_user("1"))["proactive_count"],1)

    async def test_recent_topic_delivered_case_insensitive(self):
        """v1.26.5（Issue #30）：投递侧 lower() 后，含大写字母的 topic 也能命中去重窗口。"""
        now=time.time()
        for oid,topic in (("o1","Signal@1kHz"),("o2","beacon@2mhz")):
            await self.store.add_opportunity({"id":oid,"framework_id":"f1","topic":topic,
                "motive":"m","weight":1.0,"expires_at":now+3600})
            await self.store.add_proactive_pending("e-"+oid,"u1",oid,"s1",now,now+600)
        since=now-6*3600
        self.assertTrue(await self.store.recent_topic_delivered("u1","signal@1khz",since))
        self.assertTrue(await self.store.recent_topic_delivered("u1","beacon@2mhz",since))
        self.assertFalse(await self.store.recent_topic_delivered("u2","signal@1khz",since))

    def test_recent_day_overlap_gate(self):
        """v1.27.0（Issue #33）：生成结果非固定节点与近 3 天重合 ≥50% → 判为重复。"""
        svc=ScheduleService.__new__(ScheduleService)
        # v1.27.0：闸门会读模板取用户固定节点豁免集；给 bare 实例最小模板上下文（空目录→无模板→豁免集为空）。
        svc.plugin_dir=Path(self.tmp.name); svc.config=MaiLifeSettings(); svc.logger=DummyLogger(); svc._db_template={}
        now=datetime(2026,11,8,3,0,tzinfo=timezone(timedelta(hours=8)))
        recent={"拼拼图","整理读书笔记","散步"}
        # 全部非固定节点均与近期重合 → True
        self.assertTrue(svc._recent_day_overlap(now,
            [{"kind":"leisure","summary":"拼拼图"},{"kind":"study","summary":"整理读书笔记"},
             {"kind":"leisure","summary":"散步"},{"kind":"work","summary":"新活动"}],recent))
        # 低于阈值 → False
        self.assertFalse(svc._recent_day_overlap(now,
            [{"kind":"leisure","summary":"拼拼图"},{"kind":"work","summary":"全新活动"}],recent))
        # 固定节点不参与重合比对
        self.assertFalse(svc._recent_day_overlap(now,
            [{"kind":"sleep","summary":"睡觉"},{"kind":"meal","summary":"吃饭"}],recent))

    def test_qq_id_accepts_official_openid(self):
        """v1.26.5（Issue #34）：_qq_id 放宽为字母数字下划线横线，官方网关 OpenID 可直接填入。"""
        from Mai_life.config import _qq_id
        self.assertEqual(_qq_id("C2C1ABCD1234567890EFGH","私聊用户"), "C2C1ABCD1234567890EFGH")
        self.assertEqual(_qq_id("123456","私聊用户"), "123456")           # 纯数字不变
        with self.assertRaises(ValueError):
            _qq_id("有中文","私聊用户")
        with self.assertRaises(ValueError):
            _qq_id("a b c","私聊用户")                                    # 空格不允许

    async def test_proactive_confirmation_matches_exact_host_task(self):
        await self.store.sync_users([UserProfile(user_id="1")]); await self.store.set_user_stream("1","s1")
        now=time.time()
        await self.store.add_proactive_pending("e1","1","o1","s1",now,now+120)
        await self.store.add_proactive_pending("e2","1","o2","s1",now+0.1,now+120)
        await self.store.set_proactive_task_id("e1","proactive:test:1")
        await self.store.set_proactive_task_id("e2","proactive:test:2")
        event=await self.store.pending_proactive_for_task("s1","proactive:test:1",now+1)
        self.assertEqual(event["id"],"e1")
        self.assertTrue(await self.store.mark_pending_sent("s1",now+1,event_id="e1"))
        self.assertEqual((await self.store.get_user("1"))["proactive_count"],1)
        remaining=self.store.conn.execute("SELECT status FROM proactive_events WHERE id='e2'").fetchone()
        self.assertEqual(remaining[0],"pending")

    async def test_exact_after_send_can_settle_when_platform_io_crosses_expiry(self):
        await self.store.sync_users([UserProfile(user_id="1")]); await self.store.set_user_stream("1","s1")
        now=time.time(); await self.store.add_proactive_pending("e1","1","o1","s1",now,now+0.01)
        await self.store.set_proactive_task_id("e1","proactive:test:1")
        self.assertTrue(await self.store.mark_pending_sent("s1",now+1,event_id="e1"))
        self.assertEqual((await self.store.get_user("1"))["proactive_count"],1)

    async def test_expired_event_still_settles_by_host_task_id(self):
        """发送确认跨越过期边界（事件已被 expire_pending 标记）后仍能按 host_task_id 结算。"""
        await self.store.sync_users([UserProfile(user_id="1")]); await self.store.set_user_stream("1","s1")
        now=time.time()
        await self.store.add_opportunity({"id":"o1","framework_id":"f","topic":"t","motive":"m","weight":0.5,"expires_at":now+3600})
        await self.store.consume_opportunity("o1","1",now)
        await self.store.add_proactive_pending("e1","1","o1","s1",now,now+0.01)
        await self.store.set_proactive_task_id("e1","proactive:test:1")
        await self.store.expire_pending(now+1,max_retries=2)
        self.assertEqual(self.store.conn.execute("SELECT status FROM proactive_events WHERE id='e1'").fetchone()[0],"expired")
        self.assertEqual(self.store.conn.execute("SELECT consumed_at FROM proactive_opportunities WHERE id='o1'").fetchone()[0],0)
        self.assertTrue(await self.store.mark_pending_sent("s1",now+2,host_task_id="proactive:test:1"))
        self.assertEqual((await self.store.get_user("1"))["proactive_count"],1)
        # 幂等：sent_at>0 后不再重复结算。
        self.assertFalse(await self.store.mark_pending_sent("s1",now+3,host_task_id="proactive:test:1"))
        self.assertEqual((await self.store.get_user("1"))["proactive_count"],1)

    async def test_expire_pending_stops_releasing_after_retry_limit(self):
        await self.store.sync_users([UserProfile(user_id="1")]); await self.store.set_user_stream("1","s1")
        now=time.time()
        await self.store.add_opportunity({"id":"o1","framework_id":"f","topic":"t","motive":"m","weight":0.5,"expires_at":now+3600})
        await self.store.consume_opportunity("o1","1",now)
        await self.store.add_proactive_pending("e1","1","o1","s1",now,now+0.01)
        await self.store.expire_pending(now+1,max_retries=1)
        self.assertEqual(self.store.conn.execute("SELECT consumed_at FROM proactive_opportunities WHERE id='o1'").fetchone()[0],0)
        # 第二次触发并再次过期：历史 expired 数已达上限，机会不再释放。
        await self.store.consume_opportunity("o1","1",now+10)
        await self.store.add_proactive_pending("e2","1","o1","s1",now+10,now+10.01)
        await self.store.expire_pending(now+11,max_retries=1)
        self.assertNotEqual(self.store.conn.execute("SELECT consumed_at FROM proactive_opportunities WHERE id='o1'").fetchone()[0],0)

    async def test_proactive_skip_stats_aggregate_by_reason(self):
        await self.store.record_proactive_skip("1","quiet",time.time())
        await self.store.record_proactive_skip("1","quiet",time.time())
        await self.store.record_proactive_skip("1","low_score",time.time())
        summary=await self.store.proactive_skip_summary(time.strftime("%Y-%m-%d"))
        by_reason={item["reason"]:item["total"] for item in summary}
        self.assertEqual(by_reason["quiet"],2); self.assertEqual(by_reason["low_score"],1)

    async def test_mood_events_cap_daily_and_apply_atomically(self):
        """心情事件按日限额原子加分；只动 mood_valence，不影响状态推进游标。"""
        now=datetime(2026,9,13,12,0,tzinfo=timezone.utc)
        before=(await self.store.get_state())
        self.assertAlmostEqual(float(before["mood_valence"]),0.0)
        for _ in range(3):
            self.assertAlmostEqual(await self.store.record_mood_event("passive_reply",now),0.02)
        self.assertEqual(await self.store.record_mood_event("passive_reply",now),0.0)
        self.assertAlmostEqual(await self.store.record_mood_event("proactive_reply",now),0.03)
        state=await self.store.get_state()
        self.assertAlmostEqual(float(state["mood_valence"]),0.09)
        self.assertEqual(float(state["last_updated_at"]),float(before["last_updated_at"]))
        # 次日限额重新计数。
        self.assertAlmostEqual(await self.store.record_mood_event("passive_reply",now+timedelta(days=1)),0.02)
        # 未知事件类型不加分。
        self.assertEqual(await self.store.record_mood_event("unknown_kind",now),0.0)

    async def test_state_snapshot_is_hourly_idempotent(self):
        state={"energy":70.0,"hunger":20.0,"mood_valence":0.1,"mood_arousal":0.6,
               "sleep_phase":"awake","current_activity":"自由活动"}
        base=datetime(2026,9,13,9,5,tzinfo=timezone.utc).timestamp()
        await self.store.save_state_snapshot(base,state)
        await self.store.save_state_snapshot(base+600,state)
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM state_snapshots").fetchone()[0],1)
        await self.store.save_state_snapshot(base+3600,state)
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM state_snapshots").fetchone()[0],2)
        row=self.store.conn.execute("SELECT * FROM state_snapshots ORDER BY ts").fetchone()
        self.assertAlmostEqual(float(row["energy"]),70.0); self.assertEqual(row["sleep_phase"],"awake")

    async def test_v12_database_upgrades_to_v13_without_data_loss(self):
        """模拟生产库 v12 → v13 原地升级：书柜、日记等旧数据完整保留。"""
        await self.store.sync_users([UserProfile(user_id="1")])
        await self.store.record_interaction("1","历史消息",time.time(),9)
        await self.store.save_diary("2026-09-01","旧日记","内容","平稳","digest",time.time())
        self.store.conn.execute("UPDATE meta SET value='12' WHERE key='schema_version'")
        self.store.conn.commit()
        data_dir=str(self.store.path.parent); await self.store.close()
        reopened=LifeStore(data_dir); await reopened.initialize()
        try:
            self.assertEqual(reopened.conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0],"15")
            # 新表可用且为空。
            self.assertEqual(reopened.conn.execute("SELECT COUNT(*) FROM mood_events").fetchone()[0],0)
            self.assertEqual(reopened.conn.execute("SELECT COUNT(*) FROM state_snapshots").fetchone()[0],0)
            # 旧数据完整：互动、日记、书柜（含日记书柜化）全部保留。
            self.assertEqual(reopened.conn.execute("SELECT COUNT(*) FROM interaction_events").fetchone()[0],1)
            self.assertEqual(reopened.conn.execute("SELECT COUNT(*) FROM diary_entries").fetchone()[0],1)
            self.assertEqual(reopened.conn.execute(
                "SELECT COUNT(*) FROM bookshelf_documents WHERE doc_type='diary'").fetchone()[0],1)
            self.assertEqual(reopened.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],1)
        finally:
            await reopened.close()

    async def test_proactive_skip_stats_respect_explicit_day(self):
        """调用方按配置时区传入自然日；服务器时区不同也不会落错日期桶。"""
        now=time.time()
        await self.store.record_proactive_skip("1","quiet",now,day="2026-08-01")
        await self.store.record_proactive_skip("1","quiet",now,day="2026-08-01")
        await self.store.record_proactive_skip("1","quiet",now,day="2026-08-02")
        # proactive_skip_summary 是“day>=since”的累计口径：08-02 只含当天，08-01 含两天。
        self.assertEqual({item["reason"]:item["total"] for item in await self.store.proactive_skip_summary("2026-08-02")},{"quiet":1})
        self.assertEqual({item["reason"]:item["total"] for item in await self.store.proactive_skip_summary("2026-08-01")},{"quiet":3})

    async def test_expire_pending_records_skip_under_explicit_day(self):
        await self.store.sync_users([UserProfile(user_id="1")]); await self.store.set_user_stream("1","s1")
        now=time.time()
        await self.store.add_opportunity({"id":"o1","framework_id":"f","topic":"t","motive":"m","weight":0.5,"expires_at":now+3600})
        await self.store.consume_opportunity("o1","1",now)
        await self.store.add_proactive_pending("e1","1","o1","s1",now,now+0.01)
        await self.store.expire_pending(now+1,max_retries=2,day="2026-08-01")
        summary=await self.store.proactive_skip_summary("2026-08-01")
        self.assertEqual([item["reason"] for item in summary],["planner_no_reply"])

    async def test_cleanup_purges_stale_operational_records(self):
        """长期运行记录按保留期清理终态行；pending 与近期行不受影响。"""
        await self.store.sync_users([UserProfile(user_id="1")]); await self.store.set_user_stream("1","s1")
        now=time.time(); old=now-200*86400
        await self.store.add_opportunity({"id":"o-old","framework_id":"f","topic":"t","motive":"m","weight":0.5,"expires_at":old})
        await self.store.add_opportunity({"id":"o-new","framework_id":"f","topic":"t","motive":"m","weight":0.5,"expires_at":now+3600})
        await self.store.add_proactive_pending("e-old","1","o-old","s1",old,old+120)
        await self.store.add_proactive_pending("e-pending","1","o-new","s1",now,now+120)
        self.assertTrue(await self.store.mark_pending_sent("s1",old,event_id="e-old"))
        await self.store.record_interaction("1","旧消息",old,9)
        await self.store.record_interaction("1","新消息",now-3600,9)
        await self.store.create_relay_candidate({"id":"r-old","kind":"group_to_private","target_user_id":"1",
            "target_stream_id":"s1","summary":"s","status":"pending","created_at":old,"expires_at":old+7200})
        await self.store.set_relay_status("r-old","expired",old+3600,"test")
        await self.store.create_relay_candidate({"id":"r-new","kind":"group_to_private","target_user_id":"1",
            "target_stream_id":"s1","summary":"s","status":"pending","created_at":now,"expires_at":now+7200})
        await self.store.record_proactive_skip("1","quiet",old,day=time.strftime("%Y-%m-%d",time.localtime(old)))
        await self.store.record_proactive_skip("1","quiet",now,day=time.strftime("%Y-%m-%d"))
        await self.store.cleanup_runtime_records(now,now,records_before=now-90*86400)
        conn=self.store.conn
        self.assertIsNone(conn.execute("SELECT 1 FROM proactive_events WHERE id='e-old'").fetchone())
        self.assertIsNotNone(conn.execute("SELECT 1 FROM proactive_events WHERE id='e-pending'").fetchone())
        self.assertIsNone(conn.execute("SELECT 1 FROM proactive_opportunities WHERE id='o-old'").fetchone())
        self.assertIsNotNone(conn.execute("SELECT 1 FROM proactive_opportunities WHERE id='o-new'").fetchone())
        self.assertEqual([str(row[0]) for row in conn.execute("SELECT content_summary FROM interaction_events")],["新消息"])
        self.assertIsNone(conn.execute("SELECT 1 FROM relay_candidates WHERE id='r-old'").fetchone())
        self.assertIsNotNone(conn.execute("SELECT 1 FROM relay_candidates WHERE id='r-new'").fetchone())
        self.assertIsNone(conn.execute("SELECT 1 FROM relay_events WHERE relay_id='r-old'").fetchone())
        self.assertIsNotNone(conn.execute("SELECT 1 FROM relay_events WHERE relay_id='r-new'").fetchone())
        self.assertEqual([str(row[0]) for row in conn.execute("SELECT day FROM proactive_skip_stats")],[time.strftime("%Y-%m-%d")])

    async def test_wake_candidate_requires_matching_message(self):
        now=time.time(); await self.store.set_wake_candidate("s1","1","m1","wake",now,now+120)
        self.assertEqual(await self.store.pop_wake_candidate("s1",now+1,"m2"),{})
        self.assertEqual((await self.store.pop_wake_candidate("s1",now+1,"m1"))["message_id"],"m1")

    async def test_reply_turn_is_reserved_once_and_can_be_released(self):
        now=time.time()
        self.assertTrue(await self.store.reserve_reply_turn("s1","m1",now,now+60))
        self.assertFalse(await self.store.reserve_reply_turn("s1","m1",now+1,now+60))
        await self.store.release_reply_turn("s1","m1")
        self.assertTrue(await self.store.reserve_reply_turn("s1","m1",now+2,now+60))

    async def test_usage_statistics_separate_sources(self):
        now=time.time()
        await self.store.record_llm_usage(created_at=now,source="plugin",task_name="utils",model_name="m",
            request_type="continuity",prompt_tokens=10,completion_tokens=5,total_tokens=15,latency_ms=20,success=True)
        await self.store.record_llm_usage(created_at=now,source="host_replyer",task_name="replyer",model_name="m",
            request_type="reply",prompt_tokens=20,completion_tokens=10,total_tokens=30,latency_ms=0,success=True)
        rows=await self.store.usage_summary(now-1)
        self.assertEqual({row["source"] for row in rows},{"plugin","host_replyer"})

    async def test_v1_user_table_is_upgraded_without_losing_user(self):
        other=tempfile.TemporaryDirectory(); path=Path(other.name)/"mai_life.db"
        conn=sqlite3.connect(path)
        conn.executescript("""
        CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        INSERT INTO meta VALUES('schema_version','1');
        CREATE TABLE users(user_id TEXT PRIMARY KEY,enabled INTEGER NOT NULL,proactive_enabled INTEGER NOT NULL,
          display_name TEXT NOT NULL,temperature REAL NOT NULL,quiet_start TEXT NOT NULL,quiet_end TEXT NOT NULL,
          stream_id TEXT NOT NULL DEFAULT '',last_user_message_at REAL NOT NULL DEFAULT 0,last_proactive_at REAL NOT NULL DEFAULT 0,
          proactive_day TEXT NOT NULL DEFAULT '',proactive_count INTEGER NOT NULL DEFAULT 0,last_relation_day TEXT NOT NULL DEFAULT '');
        INSERT INTO users VALUES('old',1,1,'旧用户',42,'00:00','08:00','',0,0,'',0,'');
        """); conn.commit(); conn.close()
        upgraded=LifeStore(other.name); await upgraded.initialize()
        user=await upgraded.get_user("old")
        self.assertEqual(user["temperature"],42); self.assertEqual(user["role"],"friend")
        await upgraded.close(); other.cleanup()

    async def test_v2_opportunity_table_gains_target_user_without_data_loss(self):
        other=tempfile.TemporaryDirectory(); path=Path(other.name)/"mai_life.db"
        conn=sqlite3.connect(path); conn.executescript("""
        CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        INSERT INTO meta VALUES('schema_version','2');
        CREATE TABLE proactive_opportunities(
          id TEXT PRIMARY KEY,framework_id TEXT NOT NULL,topic TEXT NOT NULL,motive TEXT NOT NULL,
          weight REAL NOT NULL,privacy TEXT NOT NULL,expires_at REAL NOT NULL,
          consumed_by TEXT NOT NULL DEFAULT '',consumed_at REAL NOT NULL DEFAULT 0);
        INSERT INTO proactive_opportunities VALUES('old','f1','旧契机','旧数据',0.5,'normal',9999999999,'',0);
        """); conn.commit(); conn.close()
        upgraded=LifeStore(other.name); await upgraded.initialize()
        columns={row[1] for row in upgraded.conn.execute("PRAGMA table_info(proactive_opportunities)")}
        row=upgraded.conn.execute("SELECT topic,target_user_id FROM proactive_opportunities WHERE id='old'").fetchone()
        self.assertIn("target_user_id",columns); self.assertEqual(tuple(row),("旧契机",""))
        await upgraded.close(); other.cleanup()

    async def test_invalid_schema_version_is_preserved_and_rebuilt(self):
        other=tempfile.TemporaryDirectory(); path=Path(other.name)/"mai_life.db"
        conn=sqlite3.connect(path); conn.executescript("""
        CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        INSERT INTO meta VALUES('schema_version','invalid');
        """); conn.commit(); conn.close()
        upgraded=LifeStore(other.name); await upgraded.initialize()
        backups=list(Path(other.name).glob("mai_life.incompatible.*.db"))
        self.assertEqual(len(backups),1)
        self.assertEqual(upgraded.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0],"15")
        await upgraded.close(); other.cleanup()

    async def test_corrupt_database_is_closed_preserved_and_rebuilt(self):
        other=tempfile.TemporaryDirectory(); path=Path(other.name)/"mai_life.db"
        path.write_bytes(b"not-a-sqlite-database")
        upgraded=LifeStore(other.name); await upgraded.initialize()
        self.assertEqual(len(list(Path(other.name).glob("mai_life.corrupt.*.db"))),1)
        self.assertEqual(upgraded.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0],"15")
        await upgraded.close(); other.cleanup()

    async def test_v8_to_v9_drops_skills_aliases_and_converts_legacy_quota(self):
        other=tempfile.TemporaryDirectory(); path=Path(other.name)/"mai_life.db"
        conn=sqlite3.connect(path); conn.executescript("""
        CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        INSERT INTO meta VALUES('schema_version','8');
        CREATE TABLE users(user_id TEXT PRIMARY KEY,enabled INTEGER NOT NULL,proactive_enabled INTEGER NOT NULL,
          display_name TEXT NOT NULL,temperature REAL NOT NULL,role TEXT NOT NULL DEFAULT 'friend',
          daily_proactive_max INTEGER NOT NULL DEFAULT -1,quiet_start TEXT NOT NULL,quiet_end TEXT NOT NULL,
          stream_id TEXT NOT NULL DEFAULT '',last_user_message_at REAL NOT NULL DEFAULT 0,last_proactive_at REAL NOT NULL DEFAULT 0,
          proactive_day TEXT NOT NULL DEFAULT '',proactive_count INTEGER NOT NULL DEFAULT 0,last_relation_day TEXT NOT NULL DEFAULT '');
        INSERT INTO users VALUES('10001',1,1,'手填昵称',35,'owner',-1,'00:00','08:00','private',0,0,'',0,'');
        CREATE TABLE memory_runtime(id INTEGER PRIMARY KEY,last_diary_day TEXT NOT NULL DEFAULT '',
          last_skill_day TEXT NOT NULL DEFAULT '',last_cleanup_at REAL NOT NULL DEFAULT 0);
        INSERT INTO memory_runtime VALUES(1,'2026-07-12','2026-07-12',12);
        CREATE TABLE skills(id INTEGER PRIMARY KEY,name TEXT);
        CREATE TABLE skill_events(id INTEGER PRIMARY KEY,name TEXT);
        CREATE TABLE relationship_entries(id INTEGER PRIMARY KEY,alias TEXT);
        """); conn.commit(); conn.close()
        upgraded=LifeStore(other.name); await upgraded.initialize(); await upgraded.initialize()
        tables={row[0] for row in upgraded.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        columns={row[1] for row in upgraded.conn.execute("PRAGMA table_info(memory_runtime)")}
        user=await upgraded.get_user("10001")
        self.assertFalse({"skills","skill_events","relationship_entries"}&tables)
        self.assertNotIn("last_skill_day",columns); self.assertEqual(user["daily_proactive_max"],2)
        self.assertEqual(user["display_name"],""); self.assertEqual(user["temperature"],35)
        await upgraded.close(); other.cleanup()

    async def test_v9_and_v10_upgrade_keeps_user_data_without_rebuild(self):
        """v9/v10 -> v11 升级曾因 DML 隐式事务嵌套炸库，导致整库被误替换为空库。"""
        for legacy_version,drop_search_history in ((9,True),(10,False)):
            with self.subTest(version=legacy_version):
                other=tempfile.TemporaryDirectory(); path=Path(other.name)/"mai_life.db"
                seeded=LifeStore(other.name); await seeded.initialize(); await seeded.close()
                conn=sqlite3.connect(path)
                if drop_search_history:
                    conn.execute("DROP TABLE IF EXISTS search_history")
                conn.execute("UPDATE meta SET value=? WHERE key='schema_version'",(str(legacy_version),))
                conn.execute(
                    "INSERT OR IGNORE INTO users(user_id,enabled,proactive_enabled,display_name,temperature,"
                    "role,daily_proactive_max,quiet_start,quiet_end) "
                    "VALUES('10086',1,1,'升级前昵称',66.5,'owner',2,'00:00','08:00')")
                conn.execute(
                    "INSERT OR IGNORE INTO diary_entries(day,title,content,mood_summary,created_at) "
                    "VALUES('2026-08-01','升级前日记','升级前的日记正文','平静',1754000000)")
                conn.commit(); conn.close()
                upgraded=LifeStore(other.name); await upgraded.initialize()
                self.assertEqual(
                    upgraded.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0],"15")
                self.assertEqual([],list(Path(other.name).glob("mai_life.incompatible.*.db")))
                user=await upgraded.get_user("10086")
                self.assertEqual(user["display_name"],"升级前昵称"); self.assertEqual(user["temperature"],66.5)
                diary=upgraded.conn.execute("SELECT title FROM diary_entries WHERE day='2026-08-01'").fetchone()
                self.assertEqual(diary[0],"升级前日记")
                await upgraded.close(); other.cleanup()


class ScheduleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.store=LifeStore(self.tmp.name); await self.store.initialize()
        self.config=MaiLifeSettings(); self.service=ScheduleService(self.store,self.config,DummyLLM(),str(Path(__file__).parents[1]),DummyLogger())
    async def asyncTearDown(self):
        await self.store.close(); self.tmp.cleanup()
    def test_validation_repairs_overlap(self):
        raw=[{"start":"00:00","end":"08:00","kind":"sleep","summary":"睡觉","location":"卧室"},{"start":"07:30","end":"09:00","kind":"meal","summary":"早餐","location":"家"},{"start":"12:00","end":"13:00","kind":"meal","summary":"午饭","location":"家"}]
        nodes=self.service._validate("2026-07-11",raw)
        self.assertEqual(nodes[1]["start_minute"],nodes[0]["end_minute"])
        self.assertTrue(all(a["end_minute"]<=b["start_minute"] for a,b in zip(nodes,nodes[1:])))
    def test_template_path_cannot_escape_plugin_directory(self):
        self.config.schedule.template_file="../outside.json"
        self.assertEqual(self.service._template(),{})
        self.assertTrue(self.service._fallback("2026-07-13",False))
    def test_invalid_template_array_uses_builtin_framework(self):
        path=Path(self.tmp.name)/"invalid-template.json"
        path.write_text('[{"start":"09:00","end":"10:00","kind":"leisure"}]',encoding="utf-8")
        self.config.schedule.template_file=path.name
        service=ScheduleService(self.store,self.config,DummyLLM(),self.tmp.name,DummyLogger())
        nodes=service._fallback("2026-07-13",False)
        self.assertTrue(nodes)
        self.assertGreaterEqual(sum(item["kind"]=="meal" for item in nodes),2)
        self.assertTrue(any(item["kind"]=="sleep" for item in nodes))
    def test_validation_requires_real_night_sleep_and_supports_day_end(self):
        short=[{"start":"23:00","end":"24:00","kind":"sleep","summary":"睡觉","location":"卧室"},
               {"start":"08:00","end":"09:00","kind":"meal","summary":"早餐","location":"家"},
               {"start":"12:00","end":"13:00","kind":"meal","summary":"午饭","location":"家"}]
        self.assertEqual(self.service._validate("2026-07-11",short),[])
        fallback=self.service._fallback("2026-07-11",False)
        self.assertEqual(fallback[-1]["end_minute"],1440)
    async def test_scene_applied_flag_marks_delta_as_consumed(self):
        """场景 applied 标记保证节点结束增量只执行一次（经 get_scene 观察）。"""
        day="2026-07-11"; nodes=self.service._fallback(day,False); await self.store.replace_framework(day,nodes)
        first=nodes[0]; await self.store.save_scene(first["id"],"睡觉",{"energy":5},[])
        scene=await self.store.get_scene(first["id"])
        self.assertEqual(scene["state_deltas"],{"energy":5}); self.assertEqual(int(scene["applied"]),0)
        await self.store.mark_scene_applied(first["id"])
        scene=await self.store.get_scene(first["id"])
        self.assertEqual(int(scene["applied"]),1)
        # 批量读取口径一致：applied 后的场景不会再被 timeline 重复应用。
        scenes=await self.store.get_scenes_by_framework_ids([first["id"],"missing"])
        self.assertEqual(int(scenes[first["id"]]["applied"]),1); self.assertEqual(scenes["missing"],{})

    def test_validation_requires_three_meals_when_hungry(self):
        """饥饿偏高时两餐框架不合格、三餐框架通过；不饿时仍维持两餐下限。"""
        two_meals=[{"start":"00:00","end":"08:00","kind":"sleep","summary":"睡觉","location":"卧室"},
                   {"start":"08:00","end":"09:00","kind":"meal","summary":"早餐","location":"家"},
                   {"start":"12:00","end":"13:00","kind":"meal","summary":"午饭","location":"家"},
                   {"start":"19:00","end":"23:00","kind":"leisure","summary":"放松","location":"家"},
                   {"start":"23:00","end":"24:00","kind":"sleep","summary":"入睡","location":"卧室"}]
        three_meals=two_meals+[{"start":"18:00","end":"19:00","kind":"meal","summary":"晚饭","location":"家"}]
        self.assertEqual(self.service._validate("2026-07-11",two_meals,{"hunger":80}),[])
        self.assertTrue(self.service._validate("2026-07-11",three_meals,{"hunger":80}))
        self.assertTrue(self.service._validate("2026-07-11",two_meals,{"hunger":40}))
        self.assertTrue(self.service._validate("2026-07-11",two_meals))

    async def test_ensure_day_prompt_carries_current_state_summary(self):
        """日程生成提示词必须携带当前状态摘要：饥饿偏高时明确提示保证三餐。"""
        class CapturingLLM:
            def __init__(self):self.prompt=""
            def task_available(self,kind):return kind=="schedule"
            def task_for(self,kind):return "planner"
            async def generate_json(self,prompt,system,fallback,**kwargs):
                self.prompt=prompt; return fallback
        now=datetime(2026,9,19,3,0,tzinfo=timezone(timedelta(hours=8)))
        state=await self.store.get_state()
        state["energy"]=62; state["hunger"]=90; state["mood_valence"]=-0.35
        await self.store.save_state(state)
        llm=CapturingLLM()
        service=ScheduleService(self.store,self.config,llm,str(Path(__file__).parents[1]),DummyLogger())
        nodes=await service.ensure_day(now,"人格","晴",force=True)
        self.assertTrue(nodes)
        self.assertIn("麦麦当前状态",llm.prompt)
        self.assertIn("饥饿 90/100（很高，最近经常饿）",llm.prompt)
        self.assertIn("保证正常三餐",llm.prompt)
        # 饥饿偏高时两餐 LLM 结果被拒，回退到内置三餐骨架。
        self.assertGreaterEqual(sum(node["kind"]=="meal" for node in nodes),3)

    async def test_detailed_schedule_switch_toggles_prompt(self):
        # v1.24.10：日程细化描写开关（默认关）——开启后生成提示词追加 location 具体位置与
        # 休闲段点名具体游戏/作品的硬要求（Issue 调研 L1）。
        class CapturingLLM:
            def __init__(self):self.prompt=""
            def task_available(self,kind):return kind=="schedule"
            def task_for(self,kind):return "planner"
            async def generate_json(self,prompt,system,fallback,**kwargs):
                self.prompt=prompt; return fallback
        now=datetime(2026,9,19,3,0,tzinfo=timezone(timedelta(hours=8)))
        llm_off=CapturingLLM()
        service_off=ScheduleService(self.store,self.config,llm_off,str(Path(__file__).parents[1]),DummyLogger())
        await service_off.ensure_day(now,"人格","晴",force=True)
        self.assertNotIn("细化模式",llm_off.prompt)
        self.config.schedule.detailed_schedule=True
        llm_on=CapturingLLM()
        service_on=ScheduleService(self.store,self.config,llm_on,str(Path(__file__).parents[1]),DummyLogger())
        await service_on.ensure_day(now,"人格","晴",force=True)
        self.assertIn("细化模式",llm_on.prompt)
        self.assertIn("场所+具体位置",llm_on.prompt)
        self.assertIn("点名具体的游戏/作品",llm_on.prompt)

    async def test_template_validation_and_status(self):
        # v1.25.0：模板校验——仓库模板合法→ok(file)；缺文件→missing；坏字段→invalid+回退内置骨架。
        # v1.27.0：状态串带来源后缀（DB 优先时为 ok(db)），文件来源为 ok(file)。
        service=ScheduleService(self.store,self.config,DummyLLM(),str(Path(__file__).parents[1]),DummyLogger())
        self.assertEqual(service.template_status(),"ok(file)")
        service2=ScheduleService(self.store,self.config,DummyLLM(),self.tmp.name,DummyLogger())
        self.assertEqual(service2.template_status(),"missing")
        Path(self.tmp.name,"mai_template.json").write_text(
            '{"workday":[{"start":"25:00","end":"01:00","kind":"party","summary":"","location":"x","energy_load":0,"shareability":0.5}],"weekend":[]}',
            encoding="utf-8")
        status=service2.template_status()
        self.assertTrue(status.startswith("invalid") and "个问题" in status, status)
        # 校验失败整份弃用：提示词参考回退内置骨架（永远合法）。
        class CapturingLLM:
            def __init__(self):self.prompt=""
            def task_available(self,kind):return kind=="schedule"
            def task_for(self,kind):return "planner"
            async def generate_json(self,prompt,system,fallback,**kwargs):
                self.prompt=prompt; return fallback
        llm=CapturingLLM()
        service3=ScheduleService(self.store,self.config,llm,self.tmp.name,DummyLogger())
        now=datetime(2026,9,19,3,0,tzinfo=timezone(timedelta(hours=8)))
        await service3.ensure_day(now,"人格","晴",force=True)
        # 参考节奏已剥离 summary（Issue #18）：骨架只贡献 start/end/kind 结构。
        self.assertIn('"kind": "sleep"',llm.prompt)
        self.assertNotIn("安稳睡觉",llm.prompt)
        self.assertNotIn("party",llm.prompt)

    async def test_offline_timeline_crosses_sleep_and_meal_boundaries(self):
        start=datetime(2026,7,9,22,0,tzinfo=timezone(timedelta(hours=8)))
        now=datetime(2026,7,10,10,0,tzinfo=start.tzinfo)
        state=await self.store.get_state(); state["last_updated_at"]=start.timestamp(); await self.store.save_state(state)
        timeline=await self.service.state_timeline(start,now)
        self.config.memory.dream_probability=1  # 概率做梦默认 0.35：锁定确定性生成，断言不变
        engine=LifeStateEngine(self.store,self.config,DummyLLM(),DummyLogger())
        nodes=self.service._fallback(now.date().isoformat(),False)
        current,_=self.service.current_and_next(nodes,now.hour*60+now.minute-1)
        result=await engine.advance_timeline(now,timeline,current,None)
        self.assertEqual(result["state"]["sleep_phase"],"awake")
        self.assertLess(result["state"]["hunger"],20)
        self.assertTrue(await self.store.latest_dream())


    async def test_ensure_day_prompt_carries_variety_context(self):
        """日程生成提示词必须携带变化源：最近几天、历法、兴趣素材与具体化约束。"""
        class CapturingLLM:
            def __init__(self):self.prompt=""
            def task_available(self,kind):return kind=="schedule"
            def task_for(self,kind):return "planner"
            async def generate_json(self,prompt,system,fallback,**kwargs):
                self.prompt=prompt; return fallback
        now=datetime(2026,9,19,3,0,tzinfo=timezone(timedelta(hours=8)))
        yesterday=(now-timedelta(days=1)).date().isoformat()
        await self.store.replace_framework(yesterday,self.service._fallback(yesterday,False))
        await self.store.save_exploration_note({"id":"n1","topic":"深海火山","query":"q","summary":"s",
            "source_urls":[],"created_at":now.timestamp(),"relevance_score":0.5,
            "relevance_reason":"","opportunity_id":"","expires_at":now.timestamp()+86400})
        await self.store.create_bookshelf_document({"id":"w1","doc_type":"work","work_type":"essay",
            "title":"旧作","privacy":"public","status":"archived","created_at":1.0})
        llm=CapturingLLM()
        service=ScheduleService(self.store,self.config,llm,str(Path(__file__).parents[1]),DummyLogger())
        nodes=await service.ensure_day(now,"人格","晴",force=True,
            environment={"day_type":"周六","holiday":"","lunar":"七廿八","solar_term":"白露"})
        self.assertTrue(nodes)
        prompt=llm.prompt
        self.assertIn("最近几天的安排",prompt)
        self.assertIn("短暂午休",prompt)
        self.assertIn("今日历法",prompt); self.assertIn("白露",prompt)
        self.assertIn("活动灵感",prompt); self.assertIn("深海火山",prompt); self.assertIn("《旧作》",prompt)
        self.assertIn("禁止'处理自己的事情'",prompt)
        self.assertEqual(await self.store.get_framework(now.date().isoformat()),nodes)

    async def test_ensure_day_overlap_check_rejects_recent_repeat(self):
        """v1.26.6 修复回归（Issue #33）：check lambda 必须真正执行到 _recent_day_overlap。

        桩 LLM 返回合法且非模板复刻的框架，第二个条件 template_copycat 为 False，
        第三个条件（近期重复闸门）因此被真正调用——v1.26.5 的参数个数错误就在此暴露。
        首轮与近 3 天非固定节点全部重合 → 判为重复重试；次轮全新框架 → 被接受落库。
        """
        class SwitchingLLM:
            def __init__(self,payloads):self.payloads=list(payloads);self.calls=0;self.prompt=""
            def task_available(self,kind):return kind=="schedule"
            def task_for(self,kind):return "planner"
            async def generate_json(self,prompt,system,fallback,**kwargs):
                self.prompt=prompt
                payload=self.payloads[min(self.calls,len(self.payloads)-1)]
                self.calls+=1
                return payload
        now=datetime(2026,11,8,3,0,tzinfo=timezone(timedelta(hours=8)))
        past_nodes=[
            {"start":"00:00","end":"08:00","kind":"sleep","summary":"睡觉","location":"卧室"},
            {"start":"08:00","end":"09:00","kind":"meal","summary":"吃早餐","location":"家"},
            {"start":"12:00","end":"13:00","kind":"meal","summary":"吃午饭","location":"家"},
            {"start":"14:00","end":"16:00","kind":"leisure","summary":"拼完上次的拼图","location":"家"},
            {"start":"19:00","end":"21:00","kind":"leisure","summary":"扫描旧照片归档","location":"家"},
            {"start":"23:00","end":"24:00","kind":"sleep","summary":"准备睡觉","location":"卧室"}]
        for offset in (1,2,3):
            past=(now-timedelta(days=offset)).date().isoformat()
            await self.store.replace_framework(past,self.service._validate(past,past_nodes))
        repeated=[
            {"start":"00:00","end":"08:00","kind":"sleep","summary":"睡觉","location":"卧室","shareability":0.05},
            {"start":"08:00","end":"09:00","kind":"meal","summary":"吃早餐","location":"家","shareability":0.25},
            {"start":"12:00","end":"13:00","kind":"meal","summary":"吃午饭","location":"家","shareability":0.4},
            {"start":"14:00","end":"16:00","kind":"leisure","summary":"拼完上次的拼图","location":"家","shareability":0.3},
            {"start":"19:00","end":"21:00","kind":"leisure","summary":"扫描旧照片归档","location":"家","shareability":0.5},
            {"start":"23:00","end":"24:00","kind":"sleep","summary":"准备睡觉","location":"卧室","shareability":0.05}]
        fresh=[
            {"start":"00:00","end":"08:00","kind":"sleep","summary":"睡觉","location":"卧室","shareability":0.05},
            {"start":"08:00","end":"09:00","kind":"meal","summary":"吃早餐","location":"家","shareability":0.25},
            {"start":"12:00","end":"13:00","kind":"meal","summary":"吃午饭","location":"家","shareability":0.4},
            {"start":"14:00","end":"16:00","kind":"leisure","summary":"给绿植换盆","location":"阳台","shareability":0.3},
            {"start":"19:00","end":"21:00","kind":"leisure","summary":"整理旅行照片","location":"家","shareability":0.5},
            {"start":"23:00","end":"24:00","kind":"sleep","summary":"准备睡觉","location":"卧室","shareability":0.05}]
        llm=SwitchingLLM([repeated,fresh])
        service=ScheduleService(self.store,self.config,llm,str(Path(__file__).parents[1]),DummyLogger())
        service.retry_backoff=(0.0,0.0)
        nodes=await service.ensure_day(now,"人格","晴",force=True)
        self.assertEqual(llm.calls,2)  # 首轮判重被拒，次轮通过
        summaries={" ".join(str(n.get("summary") or "").split()) for n in nodes if str(n.get("kind")) not in {"sleep","meal","nap"}}
        self.assertEqual(summaries,{"给绿植换盆","整理旅行照片"})
        self.assertEqual(await self.store.get_framework(now.date().isoformat()),nodes)


class RestAndStateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.store=LifeStore(self.tmp.name); await self.store.initialize()
        self.config=MaiLifeSettings(); self.config.rest_gate.enabled=True
        self.state_engine=LifeStateEngine(self.store,self.config,DummyLLM(),DummyLogger())
        self.gate=RestGate(self.store,self.config,DummyLLM(),self.state_engine,DummyLogger())
        self.now=datetime(2026,7,11,2,0,tzinfo=timezone(timedelta(hours=8)))
    async def asyncTearDown(self):
        await self.store.close(); self.tmp.cleanup()
    async def test_explicit_quiet_blocks_and_wakeup_allows(self):
        segment={"kind":"sleep"}
        allowed,_=await self.gate.decide("1","不用回我，继续睡",self.now,segment); self.assertFalse(allowed)
        allowed,_=await self.gate.decide("1","醒醒，有急事",self.now,segment,session_id="s1",message_id="m1"); self.assertTrue(allowed)
        self.assertEqual((await self.store.get_sleep_runtime())["awake_grace_until"],0)
        await self.gate.commit_for_send("s1",self.now)
        self.assertGreater((await self.store.get_sleep_runtime())["awake_grace_until"],self.now.timestamp())
    async def test_awake_grace_skips_rejudge(self):
        await self.state_engine.mark_woken(self.now,"test"); self.config.rest_gate.wake_probability=0
        allowed,reason=await self.gate.decide("1","普通消息",self.now,{"kind":"sleep"})
        self.assertTrue(allowed); self.assertEqual(reason,"awake_grace")
    async def test_offline_state_progress(self):
        state=await self.store.get_state(); state["last_updated_at"]=self.now.timestamp()-7200; await self.store.save_state(state)
        result=await self.state_engine.advance(self.now,{"kind":"work","summary":"工作","location":"书桌"},None)
        self.assertLess(result["state"]["energy"],70); self.assertGreater(result["state"]["hunger"],20)

    async def test_mood_regression_doubles_under_sustained_hunger(self):
        """饥饿持续偏高时基线回归翻倍：终值高于不加权口径，且不钉死在 -1 钳位边界。"""
        state=await self.store.get_state()
        state["last_updated_at"]=self.now.timestamp()-24*3600
        state["hunger"]=90; state["energy"]=100; state["mood_valence"]=0.0
        await self.store.save_state(state)
        result=await self.state_engine.advance(self.now,{"kind":"rest","summary":"休息","location":"家"},None)
        weighted=result["state"]["mood_valence"]
        # 同样驱动下不加权的终值（按原公式复算：精力>70 奖励 + 饥饿惩罚 + 原速率回归）。
        mood=0.0+0.01*24-0.04*24
        mood+=(0.15-mood)*(1.0-math.exp(-0.0175*24))
        self.assertGreater(weighted,mood)
        self.assertGreater(weighted,-0.5)

    async def test_dream_skips_nap_but_survives_nap_before_night_sleep(self):
        """午休不做梦；nap 紧接夜间睡眠时，整晚睡眠的梦境不再被误判为午休抑制。"""
        base=self.now.replace(hour=0,minute=0,second=0,microsecond=0)
        async def seed(last_hour):
            state=await self.store.get_state()
            state["last_updated_at"]=(base+timedelta(hours=last_hour)).timestamp(); state["energy"]=40
            await self.store.save_state(state)
            runtime=await self.store.get_sleep_runtime()
            runtime.update({"phase":"awake","started_at":base.timestamp(),"last_event":""})
            await self.store.save_sleep_runtime(runtime)
        async def dream_count():
            return self.store.conn.execute("SELECT COUNT(*) FROM dreams").fetchone()[0]
        engine=LifeStateEngine(self.store,self.config,DummyLLM(),DummyLogger())
        self.config.memory.dream_probability=1  # 概率做梦默认 0.35：锁定确定性生成，两条断言原样保留
        # 纯午休 4 小时：时长足够但类型是 nap，不做梦。
        await seed(13)
        await engine.advance(base+timedelta(hours=13),{"kind":"nap","summary":"午休","location":"卧室"},None)
        result=await engine.advance(base+timedelta(hours=17),{"kind":"leisure","summary":"放松","location":"家"},None)
        self.assertTrue(result["woke"]); self.assertGreaterEqual(result["sleep_duration"],3)
        self.assertEqual(await dream_count(),0)
        # 22:00 nap 紧接 22:30-06:30 夜间睡眠：醒来后生成 1 条梦境。
        await seed(22)
        await engine.advance(base+timedelta(hours=22),{"kind":"nap","summary":"打盹","location":"卧室"},None)
        await engine.advance(base+timedelta(hours=22,minutes=30),{"kind":"sleep","summary":"夜间睡眠","location":"卧室"},None)
        result=await engine.advance(base+timedelta(days=1,hours=6,minutes=30),{"kind":"meal","summary":"早饭","location":"家"},None)
        self.assertTrue(result["woke"]); self.assertGreaterEqual(result["sleep_duration"],8.0)
        self.assertEqual(await dream_count(),1)

    # 概率做梦：roll 在 advance 醒来分支（life_state.py:156），generate_dream 契约不变。
    async def _drive_night(self, engine: LifeStateEngine, night_start: datetime) -> dict[str, Any]:
        """推进一个合格夜晚（22:00 入睡、次日 06:30 自然醒），返回醒来那次 advance 的结果。"""
        state=await self.store.get_state()
        state["last_updated_at"]=night_start.timestamp(); state["energy"]=40
        await self.store.save_state(state)
        runtime=await self.store.get_sleep_runtime()
        runtime.update({"phase":"awake","started_at":night_start.timestamp(),"last_event":""})
        await self.store.save_sleep_runtime(runtime)
        await engine.advance(night_start,{"kind":"sleep","summary":"夜间睡眠","location":"卧室"},None)
        return await engine.advance(night_start+timedelta(hours=8.5),
                                    {"kind":"meal","summary":"早饭","location":"家"},None)

    async def _dream_count(self) -> int:
        return self.store.conn.execute("SELECT COUNT(*) FROM dreams").fetchone()[0]

    async def _dream_texts(self) -> list[str]:
        return [str(row[0]) for row in
                self.store.conn.execute("SELECT content FROM dreams ORDER BY created_at, id").fetchall()]

    async def test_dream_probability_zero_never_dreams_and_keeps_random_stream(self):
        """p=0：合格夜睡也永不做梦；两端点短路，不消耗全局随机流。"""
        self.config.memory.dream_probability=0
        engine=LifeStateEngine(self.store,self.config,DummyLLM(),DummyLogger())
        random.seed(1); expected=random.random()
        random.seed(1)
        result=await self._drive_night(engine,self.now.replace(hour=22))
        self.assertTrue(result["woke"]); self.assertGreaterEqual(result["sleep_duration"],3)
        self.assertEqual(await self._dream_count(),0)
        self.assertEqual(random.random(),expected)

    async def test_dream_probability_one_dreams_every_eligible_night(self):
        """p=1 且上限默认 0：连睡 3 个合格夜，每晚必做。"""
        self.config.memory.dream_probability=1
        self.assertEqual(self.config.memory.dream_weekly_max,0)
        engine=LifeStateEngine(self.store,self.config,DummyLLM(),DummyLogger())
        base=self.now.replace(hour=0,minute=0,second=0,microsecond=0)
        for day in range(3):
            result=await self._drive_night(engine,base+timedelta(days=day,hours=22))
            self.assertTrue(result["woke"]); self.assertGreaterEqual(result["sleep_duration"],3)
            self.assertEqual(await self._dream_count(),day+1)

    async def test_dream_weekly_max_caps_consecutive_nights(self):
        """每周上限生效：p=1 + 每周上限 2，连睡 5 夜恰好 2 条且落在前两夜（门的先后顺序由源码保证，本用例不锁定）。"""
        self.config.memory.dream_probability=1; self.config.memory.dream_weekly_max=2
        engine=LifeStateEngine(self.store,self.config,DummyLLM(),DummyLogger())
        base=self.now.replace(hour=0,minute=0,second=0,microsecond=0)
        for day in range(5):
            await self._drive_night(engine,base+timedelta(days=day,hours=22))
            self.assertEqual(await self._dream_count(),min(day+1,2))

    async def test_dream_weekly_max_window_slides_past_seven_days(self):
        """近 7 天滚动窗口：8 天前的旧梦不占额度；最早的梦滑出窗口后额度重新释放。"""
        self.config.memory.dream_probability=1; self.config.memory.dream_weekly_max=2
        engine=LifeStateEngine(self.store,self.config,DummyLLM(),DummyLogger())
        base=self.now.replace(hour=0,minute=0,second=0,microsecond=0)
        # 第 0 夜醒来于 base+1d 06:30；先塞一条 8 天前的梦，它已滑出 [wake-7d, wake) 窗口。
        wake0=base+timedelta(days=1,hours=6,minutes=30); old=wake0.timestamp()-8*86400
        await self.store.add_dream("八天前的一场梦",0.0,0.5,old-8.5*3600,None,created_at=old)
        self.assertEqual(await self._dream_count(),1)
        # 前两夜各做一个：若把窗口换成历史全量计数，第 1 夜就会被旧梦顶到上限而拦死。
        result=await self._drive_night(engine,base+timedelta(days=0,hours=22))
        self.assertTrue(result["woke"]); self.assertEqual(await self._dream_count(),2)
        result=await self._drive_night(engine,base+timedelta(days=1,hours=22))
        self.assertTrue(result["woke"]); self.assertEqual(await self._dream_count(),3)
        # 第 3 夜：窗口内已有 2 条，上限门先于概率门拦下（上限边界本身既有用例已覆盖）。
        await self._drive_night(engine,base+timedelta(days=2,hours=22))
        self.assertEqual(await self._dream_count(),3)
        # 第 8 夜：第 0 夜的梦滑出 7 天窗口，额度释放可以再做梦；
        # 历史全量计数会看到 2 条旧梦继续拦，本断言即钉住"过期梦境退出窗口"的滚动语义。
        result=await self._drive_night(engine,base+timedelta(days=8,hours=22))
        self.assertTrue(result["woke"]); self.assertEqual(await self._dream_count(),4)

    async def test_dream_probability_partial_nights_are_reproducible_under_seed(self):
        """中间概率：固定种子下连睡 5 夜只做一部分，且同种子重跑计数与梦境逐位一致。"""
        async def run(seed_value: int) -> list[str]:
            random.seed(seed_value)
            engine=LifeStateEngine(self.store,self.config,DummyLLM(),DummyLogger())
            base=self.now.replace(hour=0,minute=0,second=0,microsecond=0)
            for day in range(5):
                await self._drive_night(engine,base+timedelta(days=day,hours=22))
            return await self._dream_texts()
        self.config.memory.dream_probability=0.5
        first=await run(20260717)
        self.assertGreater(len(first),0); self.assertLess(len(first),5)
        # 重建存储后同种子重跑：随机流可复现，梦境条数逐位相同。
        await self.store.close(); self.tmp.cleanup()
        self.tmp=tempfile.TemporaryDirectory(); self.store=LifeStore(self.tmp.name); await self.store.initialize()
        self.assertEqual(await run(20260717),first)

    async def test_dream_probability_one_still_respects_nap_and_short_sleep(self):
        """p=1 不破坏既有前置条件：纯午休与短睡（<3 小时）都不做梦。"""
        self.config.memory.dream_probability=1
        engine=LifeStateEngine(self.store,self.config,DummyLLM(),DummyLogger())
        base=self.now.replace(hour=0,minute=0,second=0,microsecond=0)
        async def reset(last_at: datetime):
            state=await self.store.get_state()
            state["last_updated_at"]=last_at.timestamp(); state["energy"]=40
            await self.store.save_state(state)
            runtime=await self.store.get_sleep_runtime()
            runtime.update({"phase":"awake","started_at":last_at.timestamp(),"last_event":""})
            await self.store.save_sleep_runtime(runtime)
        # 纯午休 4 小时：时长足够但类型是 nap，概率门不介入。
        nap_start=base+timedelta(hours=13)
        await reset(nap_start)
        await engine.advance(nap_start,{"kind":"nap","summary":"午休","location":"卧室"},None)
        result=await engine.advance(nap_start+timedelta(hours=4),{"kind":"leisure","summary":"放松","location":"家"},None)
        self.assertTrue(result["woke"]); self.assertGreaterEqual(result["sleep_duration"],3)
        self.assertEqual(await self._dream_count(),0)
        # 夜间短睡 1.5 小时：类型正确但时长不足 3 小时，同样不做梦。
        night_start=base+timedelta(hours=23)
        await reset(night_start)
        await engine.advance(night_start,{"kind":"sleep","summary":"夜间睡眠","location":"卧室"},None)
        result=await engine.advance(night_start+timedelta(hours=1.5),{"kind":"meal","summary":"夜宵","location":"家"},None)
        self.assertTrue(result["woke"]); self.assertLess(result["sleep_duration"],3)
        self.assertEqual(await self._dream_count(),0)

    async def test_body_cycle_applies_mild_adjustments(self):
        """经期内只做轻度修正：精力消耗提高约 10%，心情增量低于非经期。"""
        base=self.now.replace(hour=9,minute=0,second=0,microsecond=0); start=base-timedelta(hours=8)
        async def run(in_period: bool) -> dict[str, Any]:
            self.config.state.body_cycle_enabled=in_period
            self.config.state.body_cycle_start_date=base.date().isoformat() if in_period else ""
            state=await self.store.get_state()
            state.update({"energy":100.0,"hunger":20.0,"mood_valence":0.0,"mood_arousal":0.6,
                          "last_updated_at":start.timestamp()})
            await self.store.save_state(state)
            result=await self.state_engine.advance(base,{"kind":"work","summary":"工作","location":"书桌"},None)
            return result["state"]
        on=await run(True); off=await run(False)
        self.assertEqual(on["body_cycle"],"周期第1天"); self.assertEqual(off["body_cycle"],"未启用")
        # 精力消耗：经期恰为非经期的 1.1 倍。
        self.assertAlmostEqual(100-off["energy"],(100-on["energy"])/1.1,places=6)
        # 心情增量：经期被轻抑，低于非经期。
        self.assertLess(on["mood_valence"],off["mood_valence"])

    async def test_gate_requires_time_window_or_listed_segment(self):
        """v1.23.5 闸门生效方式：按设定时间=只认时间窗（起止相同该窗永不生效）；按日程判断=段型命中即拦。"""
        daytime=self.now.replace(hour=10)
        self.config.rest_gate.wake_probability=0
        allowed,reason=await self.gate.decide("1","普通消息",daytime,{"kind":"sleep"})
        self.assertTrue(allowed); self.assertEqual(reason,"outside_gate_window")
        allowed,reason=await self.gate.decide("1","普通消息",daytime,{"kind":"meal"})
        self.assertTrue(allowed); self.assertEqual(reason,"outside_gate_window")
        # 夜窗起止相同（停用）：时间窗模式不拦；切到按日程判断后默认列表内的 sleep 拦。
        self.config.rest_gate.night_start="10:00"; self.config.rest_gate.night_end="10:00"
        allowed,reason=await self.gate.decide("1","普通消息",daytime,{"kind":"sleep"})
        self.assertTrue(allowed); self.assertEqual(reason,"outside_gate_window")
        self.config.rest_gate.gate_mode="schedule"
        allowed,reason=await self.gate.decide("1","普通消息",daytime,{"kind":"sleep"})
        self.assertFalse(allowed); self.assertEqual(reason,"probability:0.00")
        self.assertFalse(self.gate._in_window("22:30","08:00","08:00"))
        self.assertFalse(self.gate._in_window("00:00","00:00","00:00"))

    async def test_model_gate_honors_quiet_and_safety_dimensions(self):
        self.config.rest_gate.mode="llm"
        quiet=RestGate(self.store,self.config,GateLLM({"score":100,"should_reply":True,"do_not_disturb":90}),
                       self.state_engine,DummyLogger())
        allowed,_=await quiet.decide("1","我先自己静一静",self.now,{"kind":"sleep"})
        self.assertFalse(allowed)
        safety=RestGate(self.store,self.config,GateLLM({"score":10,"should_reply":False,"safety_risk":95}),
                        self.state_engine,DummyLogger())
        allowed,_=await safety.decide("1","我现在有些不对劲",self.now,{"kind":"sleep"})
        self.assertTrue(allowed)


class LLMRouteTests(unittest.TestCase):
    """SDK 2.8.1 任务路由契约：签名含 task_name 时显式传任务名；旧 SDK 用 model 传任务名。"""

    @staticmethod
    def _make_service(llm):
        class Ctx:
            pass
        ctx = Ctx(); ctx.llm = llm; ctx.logger = DummyLogger()
        return LLMService(ctx, MaiLifeSettings(), store=None)

    def test_new_sdk_routes_by_task_name(self):
        captured = {}
        class NewSDKLLM:
            async def generate(self, prompt, model="", temperature=None, max_tokens=None,
                               *, task_name="utils", model_name="", **kwargs):
                captured.update({"model": model, "task_name": task_name, "prompt": prompt})
                return {"success": True, "response": "ok"}
            async def get_available_models(self): return ["planner"]
        service = self._make_service(NewSDKLLM())
        self.assertEqual(asyncio.run(service.generate("你好", task_kind="reasoning")), "ok")
        self.assertEqual(captured["task_name"], "planner")
        self.assertEqual(captured["model"], "")

    def test_schedule_and_scene_default_to_fast_task(self):
        """v1.14.14：日程/场景细化默认走快模型——慢推理模型一次 27-30 秒会撞穿 30 秒超时。"""
        service = self._make_service(None)
        self.assertEqual(service.task_for("schedule"), "utils")
        self.assertEqual(service.task_for("scene_detail"), "utils")
        config = MaiLifeSettings()
        config.models.schedule_task = "planner"
        config.models.scene_detail_task = "replyer"
        service = LLMService(_Ctx(), config, None)
        self.assertEqual(service.task_for("schedule"), "planner")
        self.assertEqual(service.task_for("scene_detail"), "replyer")

    def test_output_limit_defaults_to_unlimited(self):
        """v1.14.14：默认不限制（0）；显式正数优先，全局配置兜底。"""
        service = self._make_service(None)
        self.assertIsNone(service._output_limit(0))
        self.assertEqual(service._output_limit(900), 900)
        config = MaiLifeSettings()
        config.models.max_output_tokens = 800
        service = LLMService(_Ctx(), config, None)
        self.assertEqual(service._output_limit(0), 800)
        self.assertEqual(service._output_limit(300), 300)  # 调用方显式值仍优先

    def test_generate_omits_max_tokens_when_unlimited(self):
        captured = {}
        class NewSDKLLM:
            async def generate(self, prompt, **kwargs):
                captured.update(kwargs)
                return {"success": True, "response": "ok"}
            async def get_available_models(self): return ["planner"]
        service = self._make_service(NewSDKLLM())
        self.assertEqual(asyncio.run(service.generate("你好", max_tokens=0)), "ok")
        self.assertNotIn("max_tokens", captured)  # None 时压根不下发该字段

    def test_generate_sends_configured_cap(self):
        captured = {}
        class NewSDKLLM:
            async def generate(self, prompt, model="", temperature=None, max_tokens=None,
                               *, task_name="utils", model_name="", **kwargs):
                captured.update({"max_tokens": max_tokens})
                return {"success": True, "response": "ok"}
            async def get_available_models(self): return ["planner"]
        config = MaiLifeSettings(); config.models.max_output_tokens = 640
        service = LLMService(_Ctx(NewSDKLLM()), config, None)
        self.assertEqual(asyncio.run(service.generate("你好")), "ok")
        self.assertEqual(captured["max_tokens"], 640)

    def test_empty_response_with_reasoning_is_reported(self):
        """v1.14.14：推理模型把预算烧在思考链上时正文为空，必须与"答了但解析失败"区分开。"""
        class ReasoningOnlyLLM:
            async def generate(self, prompt, model="", temperature=None, max_tokens=None,
                               *, task_name="utils", model_name="", **kwargs):
                return {"success": True, "response": "", "reasoning": "让我想想……" * 50}
            async def get_available_models(self): return ["planner"]
        logger = _RecordingLogger()
        service = LLMService(_Ctx(ReasoningOnlyLLM(), logger), MaiLifeSettings(), None)
        self.assertEqual(asyncio.run(service.generate("你好")), "")
        text = chr(10).join(logger.lines)
        self.assertIn("模型只返回思考链", text)
        self.assertIn("response=", text)

    def test_empty_response_without_reasoning_stays_quiet(self):
        class EmptyLLM:
            async def generate(self, prompt, model="", temperature=None, max_tokens=None,
                               *, task_name="utils", model_name="", **kwargs):
                return {"success": True, "response": ""}
            async def get_available_models(self): return ["planner"]
        logger = _RecordingLogger()
        service = LLMService(_Ctx(EmptyLLM(), logger), MaiLifeSettings(), None)
        self.assertEqual(asyncio.run(service.generate("你好")), "")
        self.assertNotIn("模型只返回思考链", chr(10).join(logger.lines))

    def test_old_sdk_routes_by_model_field(self):
        captured = {}
        class OldSDKLLM:
            async def generate(self, prompt, model="", temperature=None, max_tokens=None, **kwargs):
                captured.update({"model": model, "prompt": prompt, "extra": set(kwargs)})
                return {"success": True, "response": "ok"}
            async def get_available_models(self): return ["planner"]
        service = self._make_service(OldSDKLLM())
        self.assertEqual(asyncio.run(service.generate("你好", task_kind="reasoning")), "ok")
        self.assertEqual(captured["model"], "planner")
        self.assertNotIn("task_name", captured["extra"])


class LLMRetryTests(unittest.IsolatedAsyncioTestCase):
    """v1.25.0：generate_json_retry——瞬时失败退避重试、耗尽回退/抛错、attempts=1 等价直调。"""

    class _FlakyLLM:
        def __init__(self, failures: int):
            self.failures = failures; self.calls = 0
        async def generate(self, prompt, model="", temperature=None, max_tokens=None, **kwargs):
            self.calls += 1
            if self.calls <= self.failures:
                return {"success": False, "error": "timeout模拟"}
            return {"success": True, "response": '{"ok":1}'}

    @staticmethod
    def _service(llm):
        class Ctx: pass
        ctx = Ctx(); ctx.llm = llm; ctx.logger = DummyLogger()
        return LLMService(ctx, MaiLifeSettings(), store=None)

    async def test_retry_recovers_after_transient_failures(self):
        llm = self._FlakyLLM(failures=2)
        result = await self._service(llm).generate_json_retry("p", "s", {"fallback": True},
                                                              attempts=3, backoff=(0, 0))
        self.assertEqual(result, {"ok": 1})
        self.assertEqual(llm.calls, 3)

    async def test_retry_exhausts_to_fallback(self):
        llm = self._FlakyLLM(failures=99)
        result = await self._service(llm).generate_json_retry("p", "s", {"fallback": True},
                                                              attempts=3, backoff=(0, 0))
        self.assertEqual(result, {"fallback": True})
        self.assertEqual(llm.calls, 3)

    async def test_retry_raise_on_failure_propagates(self):
        llm = self._FlakyLLM(failures=99)
        with self.assertRaises(RuntimeError):
            await self._service(llm).generate_json_retry("p", "s", {"fallback": True},
                                                         attempts=2, backoff=(0, 0), raise_on_failure=True)

    async def test_attempts_one_is_direct_call(self):
        llm = self._FlakyLLM(failures=1)
        result = await self._service(llm).generate_json_retry("p", "s", {"fallback": True},
                                                              attempts=1, backoff=(0, 0))
        self.assertEqual(result, {"fallback": True})
        self.assertEqual(llm.calls, 1)


class V1236JsonFailureCounterTests(unittest.IsolatedAsyncioTestCase):
    """v1.23.6 P7：JSON 解析失败按「日|任务」内存计数，webui_usage 透出。"""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = LifeStore(self.tmp.name); await self.store.initialize()
        self.config = MaiLifeSettings()
        self.config.usage.enabled = True

    async def asyncTearDown(self):
        await self.store.close(); self.tmp.cleanup()

    def _service(self, response_text: str):
        from Mai_life.core.llm_service import LLMService
        from types import SimpleNamespace
        ctx = SimpleNamespace(logger=DummyLogger())
        class FakeLLM:
            async def generate(self, **kwargs):
                return {"success": True, "response": response_text,
                        "model": "fast-x", "prompt_tokens": 10,
                        "completion_tokens": 5, "total_tokens": 15}
            async def get_available_models(self):
                return ["utils-fast"]
        service = LLMService(ctx, self.config, self.store)
        service.ctx.llm = FakeLLM()
        service.available_tasks = {"utils-fast"}
        return service

    async def test_parse_failure_counted_per_task(self):
        service = self._service("这不是JSON")
        await service.generate_json("p", "s", {"fb": 1}, task_kind="rest_wakeup", request_type="wake")
        await service.generate_json("p", "s", {"fb": 1}, task_kind="rest_wakeup", request_type="wake")
        await service.generate_json("p", "s", {"fb": 1}, task_kind="continuity", request_type="cont")
        snapshot = service.json_failure_snapshot()
        self.assertEqual(sum(snapshot["failures"].values()), 3)  # 两任务路由到同一模型任务
        self.assertTrue(snapshot["day"])

    async def test_valid_json_not_counted(self):
        service = self._service('{"ok": true}')
        await service.generate_json("p", "s", {"fb": 1}, task_kind="rest_wakeup")
        self.assertEqual(service.json_failure_snapshot()["failures"], {})

    async def test_webui_usage_exposes_parse_failures(self):
        service = self._service("不是JSON")
        await service.generate_json("p", "s", {"fb": 1}, task_kind="continuity", request_type="cont")
        from types import SimpleNamespace
        import datetime as _dt
        def now(): return _dt.datetime(2026, 10, 25, 10, 0, tzinfo=_dt.timezone.utc)
        async def usage_summary(since): return []
        async def search_api_summary(since): return []
        plugin = SimpleNamespace(_store=self.store, _env=SimpleNamespace(now=now), _llm=service)
        from Mai_life.plugin import MaiLifePlugin
        plugin.webui_usage = MaiLifePlugin.webui_usage.__get__(plugin)
        data = await plugin.webui_usage()
        self.assertGreaterEqual(data["totals"]["parse_failures_today"], 1)
        self.assertGreaterEqual(sum(item["count"] for item in data["parse_failures"]["items"]), 1)


if __name__=="__main__": unittest.main()
