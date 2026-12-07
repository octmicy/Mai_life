from __future__ import annotations

import base64
import json
import re
import unittest
from pathlib import Path
from typing import Any

from Mai_life.config import MaiLifeSettings
from Mai_life.messaging.command_catalog import COMMAND_SECTIONS,build_command_usage_text
from Mai_life.messaging.command_reply import CommandReplyService
from Mai_life.plugin import MaiLifePlugin


COMMAND_CASES:dict[str,tuple[str,str]]={
    "/麦麦":("/麦麦","/mai"),
    "/麦麦状态":("/麦麦状态","/mai_status"),
    "/麦麦添加日期":("/麦麦添加日期 2026-08-01 生日","/mai_date_add 2026-08-01 生日"),
    "/麦麦删除日期":("/麦麦删除日期 1","/mai_date_remove 1"),
    "/麦麦确认日期":("/麦麦确认日期 1 2026-08-01","/mai_date_confirm 1 2026-08-01"),
    "/麦麦立即创作":("/麦麦立即创作","/mai_create_now"),
    "/麦麦转述":("/麦麦转述 123456 测试内容","/mai_relay 123456 测试内容"),
    "/麦麦配置":("/麦麦配置","/mai_config"),
    "/麦麦帮助":("/麦麦帮助","/mai_help"),
    "/麦麦重生日程":("/麦麦重生日程","/mai_regenerate_schedule"),
    "/麦麦重排今天":("/麦麦重排今天","/mai_replan_today"),
    "/麦麦休息测试":("/麦麦休息测试","/mai_rest_test"),
}


class DummyLogger:
    def __getattr__(self,name:str):
        del name
        return lambda *args,**kwargs:None


class DummyChat:
    def __init__(self)->None:self.exact_stream="live-private"

    async def get_stream_by_user_id(self,user_id:str,platform:str="qq")->dict[str,Any]:
        return {"success":True,"stream":{"stream_id":self.exact_stream,"user_id":user_id,"platform":platform}}

    async def get_stream_by_group_id(self,group_id:str,platform:str="qq")->dict[str,Any]:
        return {"success":True,"stream":{"stream_id":f"live-group-{group_id}","group_id":group_id,"platform":platform}}

    async def get_private_streams(self,platform:str="qq")->dict[str,Any]:
        return {"success":True,"streams":[{"stream_id":self.exact_stream,"user_id":"10001","platform":platform}]}

    async def get_group_streams(self,platform:str="qq")->dict[str,Any]:
        return {"success":True,"streams":[]}

    async def get_all_streams(self,platform:str="qq")->dict[str,Any]:
        return await self.get_private_streams(platform)

    async def open_session(self,**kwargs:Any)->dict[str,Any]:
        del kwargs
        return {"success":True,"session_id":self.exact_stream}


class DummySend:
    def __init__(self,image_result:bool=True,image_results:list[bool]|None=None)->None:
        self.image_result=image_result; self.image_results=list(image_results or [])
        self.images:list[tuple[str,str]]=[]; self.texts:list[dict[str,str]]=[]

    async def image(self,image_data:str,stream_id:str)->bool:
        self.images.append((image_data,stream_id))
        return self.image_results.pop(0) if self.image_results else self.image_result

    async def text(self,**kwargs:str)->bool:
        self.texts.append(dict(kwargs)); return True


class DummyContext:
    def __init__(self,image_result:bool=True,image_results:list[bool]|None=None)->None:
        self.logger=DummyLogger(); self.chat=DummyChat(); self.send=DummySend(image_result,image_results)


class DummyStore:
    async def get_user(self,user_id:str)->dict[str,Any]:
        return {"user_id":user_id,"enabled":True,"role":"friend"} if user_id=="10001" else {}


class CommandCatalogTests(unittest.TestCase):
    def test_catalog_matches_registered_commands_and_text_is_plain(self):
        catalog={item.command.split()[0] for section in COMMAND_SECTIONS for item in section.items}
        components=MaiLifePlugin().get_components()
        registered={str(item.get("name") or "") for item in components if item.get("type")=="COMMAND"}
        # v1.23.0 精简指令集后的口径：目录 9 项 + 菜单双名（/麦麦、/麦麦帮助）= 注册 11 条；
        # v1.28.0（#38）新增 /麦麦重排今天：目录 10 项 = 注册 12 条。
        self.assertEqual(catalog|{"/麦麦","/麦麦帮助"},registered)
        self.assertEqual(len(catalog),10); self.assertEqual(len(registered),12)
        text=build_command_usage_text()
        for command in catalog:self.assertIn(command,text)
        self.assertNotIn("/mai",text)
        self.assertNotIn("```",text); self.assertNotIn("**",text); self.assertNotIn("| ---",text)

    def test_chinese_commands_are_public_and_english_forms_remain_compatible(self):
        components={str(item.get("name") or ""):item for item in MaiLifePlugin().get_components()
                    if item.get("type")=="COMMAND"}
        self.assertEqual(set(components),set(COMMAND_CASES))
        for name,(chinese_sample,legacy_sample) in COMMAND_CASES.items():
            pattern=str((components[name].get("metadata") or {}).get("command_pattern") or "")
            self.assertIsNotNone(re.fullmatch(pattern,chinese_sample),name)
            self.assertIsNotNone(re.fullmatch(pattern,legacy_sample),name)
        # v1.23.0：ADMIN_SCOPE_ALIASES 随 /麦麦管理 删除，别名表断言一并移除。

    def test_command_matching_aligns_with_host_search_semantics(self):
        """v1.25.0：宿主 find_command_by_text 用 search（任意位置派发）——子命令 pattern 去除 ^ 后
        中段命令同样派发；全角斜杠由 unmatched 菜单兜底，/麦麦 相关输入不再漏进聊天。"""
        from Mai_life.plugin import _MAI_COMMAND_RES,_SUSPECT_COMMAND_RE
        def dispatched(text): return any(p.search(text) for p in _MAI_COMMAND_RES)
        def menu(text):
            own=any(p.search(text) for p in _MAI_COMMAND_RES)
            return (not own) and bool(_SUSPECT_COMMAND_RE.match(text))
        self.assertTrue(dispatched("帮我看下/麦麦状态"))
        self.assertTrue(dispatched("帮我 /麦麦转述 123456 你好"))
        self.assertTrue(dispatched("/麦麦状态 通知我"))
        self.assertFalse(dispatched("/麦麦状态哦"))    # 词界 lookahead：尾部粘连不误触
        self.assertFalse(dispatched("我叫/麦麦"))      # root 保留 ^：中段提及不弹菜单
        self.assertTrue(menu("／麦麦状态"))            # 全角斜杠 → 菜单兜底
        self.assertTrue(menu("／麦麦"))
        self.assertTrue(menu("/麦麦状态："))           # 标点尾缀 → 菜单
        self.assertTrue(menu("/麦麦写日记"))           # 未注册指令 → 菜单
        self.assertFalse(menu("/麦麦状态"))            # 正常命令直接派发，不进菜单

    def test_manifest_declares_browse_web_image_and_stream_capabilities(self):
        manifest=json.loads((Path(__file__).parents[1]/"_manifest.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(manifest["version"],"1.28.0")
        # v1.24.0 移除网页截图工具后，send.image 消费者是绘图联动（drawpic）转发的图片。
        self.assertIn("send.image",manifest["capabilities"])
        self.assertIn("chat.get_all_streams",manifest["capabilities"])


class CommandReplyTests(unittest.IsolatedAsyncioTestCase):
    async def test_service_resolves_live_stream_and_sends_base64_png(self):
        ctx=DummyContext(); service=CommandReplyService(ctx,ctx.logger)
        self.assertEqual(await service.resolve_live_stream_id("stale","10001"),"live-private")
        self.assertTrue(await service.send_image_bytes_with_fallback(b"png-data","stale","10001"))
        payload,stream_id=ctx.send.images[-1]
        self.assertEqual(base64.b64decode(payload),b"png-data"); self.assertEqual(stream_id,"live-private")

    async def test_direct_string_stream_result_is_supported(self):
        ctx=DummyContext()

        async def direct_stream(**kwargs:Any)->str:
            del kwargs
            return "direct-live-stream"

        ctx.chat.get_stream_by_user_id=direct_stream  # type: ignore[method-assign]
        service=CommandReplyService(ctx,ctx.logger)
        self.assertEqual(await service.resolve_live_stream_id("stale","10001"),"direct-live-stream")

    async def test_menu_commands_return_sdk_triples_and_text_fallback(self):
        # v1.23.0 起菜单只有文本路径（Pillow 生图链已移除），此处守卫三元组与文本兜底。
        ctx=DummyContext(image_result=False); plugin=MaiLifePlugin(); plugin._set_context(ctx)
        plugin._store=DummyStore()
        common={"user_id":"10001","group_id":"","stream_id":"stale","platform":"qq"}
        menu=await plugin.cmd_menu(**common,matched_groups={})
        help_result=await plugin.cmd_help(**common)
        unknown=await plugin.cmd_menu(**common,matched_groups={"content":"不存在"})
        for result in (menu,help_result,unknown):
            self.assertEqual(len(result),3); self.assertEqual(result[2],2)
        self.assertTrue(menu[0]); self.assertTrue(help_result[0]); self.assertFalse(unknown[0])
        self.assertGreaterEqual(len(ctx.send.texts),3)
        self.assertTrue(all(item["stream_id"]=="live-private" for item in ctx.send.texts))
        self.assertIn("未识别子命令",ctx.send.texts[-1]["text"])

    async def test_menu_command_always_sends_text_without_images(self):
        # 意图改变：v1.23.0 起命令菜单只发纯文本；本用例防图片路径被加回。
        ctx=DummyContext(); plugin=MaiLifePlugin(); plugin._set_context(ctx)
        plugin._store=DummyStore()
        result=await plugin.cmd_menu(
            user_id="10001",group_id="",stream_id="stale",platform="qq",matched_groups={},
        )
        self.assertEqual(result,(True,"指令结果已发送（文本降级）",2))
        self.assertEqual(ctx.send.images,[])
        self.assertIn("麦生活 · 指令中心",ctx.send.texts[-1]["text"])

    async def test_admin_without_user_profile_can_use_private_management_commands(self):
        # v1.23.0：/麦麦管理、/麦麦关系 已删，改用保留的 /麦麦状态、/麦麦休息测试 守同一契约
        # （owner 不被 admin_user_ids 锁死、无档案管理员可过 _command_access）。
        config=MaiLifeSettings.model_validate({"plugin":{"admin_user_ids":["90001"]}})
        ctx=DummyContext(image_result=False); plugin=MaiLifePlugin(); plugin._set_context(ctx)
        plugin.set_plugin_config(config.model_dump(mode="python"))
        plugin._store=DummyStore()
        common={"user_id":"90001","group_id":"","stream_id":"admin-private","platform":"qq"}

        menu=await plugin.cmd_menu(**common,matched_groups={})
        admin=await plugin.cmd_status(**common)
        relation=await plugin.cmd_rest_test(**common)

        self.assertTrue(menu[0]); self.assertTrue(admin[0]); self.assertTrue(relation[0])
        self.assertIn("麦生活 · 指令中心",ctx.send.texts[0]["text"])
        self.assertEqual(ctx.send.texts[1]["text"],"麦生活尚未初始化。")
        self.assertIn("服务尚未初始化。",ctx.send.texts[2]["text"])

        await plugin.cmd_menu(
            user_id="90001",group_id="12345",stream_id="group-stream",platform="qq",matched_groups={},
        )
        await plugin.cmd_menu(
            user_id="80001",group_id="",stream_id="other-private",platform="qq",matched_groups={},
        )
        self.assertIn("私聊用户或私聊管理员",ctx.send.texts[-2]["text"])
        self.assertIn("私聊用户或私聊管理员",ctx.send.texts[-1]["text"])

    async def test_regular_command_output_sends_text_only(self):
        # 意图改变：v1.23.0 起指令结果只发纯文本；本用例防结果卡图片路径被加回。
        ctx=DummyContext(); plugin=MaiLifePlugin(); plugin._set_context(ctx)
        plugin._store=DummyStore()
        result=await plugin.cmd_status(
            user_id="10001",group_id="",stream_id="stale",platform="qq",
        )
        self.assertEqual(result,(True,"指令结果已发送（文本降级）",2))
        self.assertEqual(ctx.send.images,[])
        self.assertIn("麦生活尚未初始化",ctx.send.texts[-1]["text"])

    async def test_regular_command_sends_original_text(self):
        # 断言原样保留：退化后返回值恰为 (True,"指令结果已发送（文本降级）",2)（D4 文案保留）。
        ctx=DummyContext(); plugin=MaiLifePlugin(); plugin._set_context(ctx)
        plugin._store=DummyStore()
        result=await plugin.cmd_status(
            user_id="10001",group_id="",stream_id="stale",platform="qq",
        )
        self.assertEqual(result,(True,"指令结果已发送（文本降级）",2))
        self.assertIn("麦生活尚未初始化",ctx.send.texts[-1]["text"])


if __name__=="__main__":unittest.main()
