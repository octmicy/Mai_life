"""Reference-image submission contract, without a host or paid image request."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import ast
import base64
import os
import tempfile
import unittest
import uuid


def load_submit():
    source = Path(__file__).resolve().parents[1] / "plugin.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    plugin = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "MaiLifePlugin")
    method = next(node for node in plugin.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "_submit_persona_ref_draw")
    namespace = {
        "Any": object, "os": os, "base64": base64, "uuid": uuid,
        "_mood_label": lambda _: "平静",
        "EnvironmentService": SimpleNamespace(weather_text=lambda _: "晴"),
        "_query_persona_ref_request": lambda self, request_id: True,  # API raise → 查询失败按存在处理
        "_DRAWPIC_SUBMIT_API": "maimai-drawpic-plugin.drawpic_submit",
        "_DRAWPIC_MIN_VERSION": "2.3.0",
    }
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"), namespace)
    return namespace["_submit_persona_ref_draw"]


def load_query():
    """AST 抽取 _query_persona_ref_request：无宿主环境下核对 drawpic 2.3.x 回执解析。"""
    source = Path(__file__).resolve().parents[1] / "plugin.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    plugin = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "MaiLifePlugin")
    method = next(node for node in plugin.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "_query_persona_ref_request")
    namespace = {
        "_DRAWPIC_REQUEST_API": "maimai-drawpic-plugin.drawpic_request",
    }
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"), namespace)
    return namespace["_query_persona_ref_request"]


class PersonaReferenceContractTests(unittest.IsolatedAsyncioTestCase):
    _query_result = True  # 默认：查询失败按存在处理

    async def submit(self, receipt, *, persona_ref_request=None, query_result=True):
        api = AsyncMock(return_value=receipt)
        async def _query_stub(request_id: str) -> bool:
            return query_result
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "ref.png").write_bytes(b"fixture-image")
            plugin = SimpleNamespace(
                _load_persona_refs=lambda: ([{"file": "ref.png"}], root),
                PERSONA_REF_MAX=3, PERSONA_REF_MAX_BYTES=1024,
                _bot_name="Fixture", _persona_ref_fail={},
                _persona_ref_request=persona_ref_request or {},
                _query_persona_ref_request=_query_stub,
                ctx=SimpleNamespace(api=SimpleNamespace(call=api), logger=Mock()),
            )
            payload = {"state": {"current_activity": "看书", "current_location": "窗边"}}
            accepted = await load_submit()(plugin, "fixture-session", payload, "2026-11-08")
        return accepted, api, plugin

    async def test_v2_receipt_is_accepted_and_reference_task_is_explicit(self):
        accepted, api, plugin = await self.submit({"accepted": True, "task_id": "fixture-task", "status": "pending"})
        self.assertTrue(accepted)
        self.assertNotIn("fixture-session", plugin._persona_ref_fail)
        # drawpic 2.3.0+：统一 API 名 drawpic_submit，不再携带 version 后缀参数。
        self.assertEqual(api.await_args.args[0], "maimai-drawpic-plugin.drawpic_submit")
        args = api.await_args.kwargs
        self.assertNotIn("version", args)
        self.assertEqual(args["task_type"], "edit_image")
        self.assertEqual(base64.b64decode(args["source_images"][0]), b"fixture-image")
        self.assertIn("看书", args["prompt"])
        self.assertIn("窗边", args["prompt"])

    async def test_rejection_is_not_success(self):
        """明确被拒 → ok=False 且清除未确认登记（测试桩 fixture 无 fail 标记写入路径）。"""
        accepted, _, plugin = await self.submit({"accepted": False, "task_id": None, "error": {"code": "INVALID_REQUEST"}})
        self.assertFalse(accepted)
        self.assertNotIn("fixture-session", plugin._persona_ref_request)

    async def test_accepted_without_task_id_is_not_a_valid_receipt(self):
        for receipt in [{"accepted": True}, {"accepted": True, "task_id": " "}, {"accepted": True, "task_id": 1}]:
            with self.subTest(receipt=receipt):
                accepted, _, _ = await self.submit(receipt)
                self.assertFalse(accepted)

    async def test_transport_success_does_not_mean_v2_acceptance(self):
        accepted, _, _ = await self.submit({"success": True, "result": {"success": True}})
        self.assertFalse(accepted)

    async def test_unconfirmed_request_query_found_suppresses_resubmit(self):
        """Issue #26：未确认请求查询确认已受理 → 本轮不重画、返回 False（不创建第二个任务）。"""
        pre_request = {"fixture-session": {
            "day": "2026-11-08", "request_id": "refdraw-abc123456789", "state": "unconfirmed"}}
        accepted, _, plugin = await self.submit(
            {"accepted": False, "task_id": None},
            persona_ref_request=pre_request, query_result=True)
        self.assertFalse(accepted)   # 查询确认已受理 → 本轮不重画
        self.assertNotIn("fixture-session", plugin._persona_ref_fail)  # 不设 fail（任务可能在生成中）
        self.assertIn("fixture-session", plugin._persona_ref_request)  # 登记保留


class QueryReceiptContractTests(unittest.IsolatedAsyncioTestCase):
    """drawpic 2.3.0+ 查询回执解析：成功直接返回任务快照（无 accepted/record 包装），
    找不到返回 REQUEST_NOT_FOUND 结构化错误；错误对象 {"code","message",...}。"""

    async def query(self, receipt=None, *, raise_exc=None):
        calls: list[tuple] = []
        async def _call(api_name, **kwargs):
            calls.append((api_name, kwargs))
            if raise_exc is not None:
                raise raise_exc
            return receipt
        plugin = SimpleNamespace(ctx=SimpleNamespace(api=SimpleNamespace(call=_call), logger=Mock()))
        result = await load_query()(plugin, "refdraw-abc123456789")
        return result, calls

    async def test_snapshot_without_wrapper_is_found(self):
        """2.3.x 成功回执 = 任务快照本体（无 accepted/record 包装）→ True。"""
        for snapshot in (
            {"task_id": "t-1", "request_id": "refdraw-abc123456789", "status": "pending", "error": None},
            {"task_id": "t-2", "status": "completed", "delivery": {"status": "sent"}},
        ):
            with self.subTest(snapshot=snapshot):
                result, calls = await self.query(snapshot)
                self.assertTrue(result)
                self.assertEqual(calls[0][0], "maimai-drawpic-plugin.drawpic_request")
                self.assertNotIn("version", calls[0][1])
                self.assertEqual(calls[0][1]["request_id"], "refdraw-abc123456789")

    async def test_request_not_found_confirms_absence(self):
        """REQUEST_NOT_FOUND → False（仅触发当日回退，不立即重画，语义安全）。"""
        result, _ = await self.query({"task_id": None, "status": "not_accepted",
                                      "error": {"code": "REQUEST_NOT_FOUND", "message": "无此请求键",
                                                "retry_query": False, "retry_submit": False}})
        self.assertFalse(result)

    async def test_other_errors_are_treated_as_found(self):
        """其余业务错误（限流/内部错误等）→ True：宁可少画，不多画。"""
        for err in ({"code": "INTERNAL_ERROR", "message": "x"}, {"code": "RATE_LIMITED", "message": "y"}):
            with self.subTest(err=err):
                result, _ = await self.query({"error": err, "task_id": None})
                self.assertTrue(result)

    async def test_transport_failure_is_treated_as_found(self):
        result, _ = await self.query(raise_exc=RuntimeError("RPC 超时"))
        self.assertTrue(result)

    async def test_missing_request_id_short_circuits(self):
        plugin = SimpleNamespace(ctx=SimpleNamespace(api=SimpleNamespace(call=AsyncMock())))
        result = await load_query()(plugin, "")
        self.assertTrue(result)
        plugin.ctx.api.call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
