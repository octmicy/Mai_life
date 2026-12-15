"""Daily framework generation and near-term scene expansion."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import random
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..core.storage import FrameworkHistoryChanged
from .schedule_replan import (
    MIN_ELAPSED_MINUTES, MIN_REMAINING_MINUTES, START_TOLERANCE_MINUTES, replan_window,
)

_ALLOWED={"meal","work","study","travel","leisure","sleep","nap","rest"}


def _shareability_number(value: Any, default: float) -> float:
    """把 shareability 归一为 0~1；bool/None/非法值一律回默认，绝不让 True 变 1.0。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, number))


def _shareability_problem(raw: Any) -> str:
    """返回拒绝原因；空串表示通过。只拦截明确的塌缩，不误伤正常的低分享日。"""
    if not isinstance(raw, list):
        return ""
    values: list[float] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        if "shareability" not in item:
            return "shareability 缺失"
        value = item["shareability"]
        if isinstance(value, bool):
            return "shareability 不能是布尔值"
        if not isinstance(value, (int, float)):
            return "shareability 必须是数字"
        number = float(value)
        if not math.isfinite(number) or not (0.0 <= number <= 1.0):
            return "shareability 必须在 0~1"
        values.append(number)
    if len(values) < 3:
        return ""
    if all(value in (0.0, 1.0) for value in values):
        return "shareability 整列只有 0/1"
    if len(values) >= 5 and len(set(values)) == 1 and values[0] == 0.3:
        return "shareability 整列等于默认值"
    return ""


_USER_CLAIM_RE = re.compile(r"(主人|用户|你|您)")
_SAFE_SCENES = {
    "sleep": "正在安静地休息",
    "meal": "正在慢慢吃东西",
    "work": "正在忙手头的工作",
    "study": "正在看书或整理笔记",
    "travel": "正在路上",
    "leisure": "正在做自己的事",
    "nap": "正在小憩",
    "rest": "正在放松",
}


def _scene_has_user_claim(item: Any) -> bool:
    """场景/机会是否替主人或用户编造了行为；第三方交给提示词约束，不做硬拦。"""
    if not isinstance(item, dict):
        return False
    parts = [str(item.get("scene") or "")]
    for opportunity in item.get("opportunities") or []:
        if isinstance(opportunity, dict):
            parts.append(str(opportunity.get("topic") or ""))
            parts.append(str(opportunity.get("motive") or ""))
    return bool(_USER_CLAIM_RE.search(" ".join(parts)))


def node_id(day: str, start_minute: int, end_minute: int, kind: str, summary: str) -> str:
    """节点 id 由内容派生（日:起:止:类型:摘要）：内容不变则 id 不变，场景与契机才能跨重排对上。"""
    seed=f"{day}:{start_minute}:{end_minute}:{kind}:{summary}"
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]

# 身份信号只从人格串里读已经写明的内容，不替用户假定身份；不同人的麦麦身份不同。
_IDENTITY_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("学生", "大学", "本科", "研究生", "硕士", "博士", "在读", "留学生",
      "大一", "大二", "大三", "大四", "高二", "高三", "初中生", "中学生"), "student"),
    (("上班", "职场", "打工人", "程序员", "工程师", "设计师", "产品经理", "老师",
      "教师", "医生", "护士", "研究员", "编辑", "运营", "实习", "会计", "律师"), "worker"),
    (("自由职业", "创作者", "写作者", "画师", "博主", "up主", "主播", "自媒体", "独立开发"), "creator"),
    (("居家", "家庭主妇", "全职妈妈", "全职爸爸", "退休"), "homebody"),
)
# 回落模板按身份定向时只改 work/study 段的方向与地点，时间结构不动。
# （v1.26.0：身份桶模板词已退出 LLM 生成提示词——见 _identity_note 的说明。）
_IDENTITY_FALLBACK: dict[str, dict[str, tuple[str, str]]] = {
    "student": {"work": ("上午去学校上课", "学校"), "study": ("下午上课或去图书馆自习", "学校")},
    "worker": {"work": ("到公司处理工作事务", "公司"), "study": ("学习专业技能或收尾未完成的方案", "公司")},
    "creator": {"work": ("在家处理创作委托", "家里"), "study": ("学新技法并整理素材", "家里")},
    "homebody": {"work": ("打理家务和日常采买", "家里"), "study": ("做兴趣手艺或收拾家里", "家里")},
}


def to_minute(text: str, *, allow_day_end: bool=False) -> int | None:
    try:
        if allow_day_end and text=="24:00":return 1440
        h,m=map(int,text.split(":"));
        if 0<=h<=23 and 0<=m<=59: return h*60+m
    except (ValueError,AttributeError):
        pass
    return None


def hhmm(value: int) -> str:
    value=max(0,min(1440,value)); return "24:00" if value==1440 else f"{value//60:02d}:{value%60:02d}"


class ScheduleService:
    def __init__(self, store: Any, config: Any, llm: Any, plugin_dir: str, logger: Any, bot_name: str = "麦麦") -> None:
        self.store=store; self.config=config; self.llm=llm; self.plugin_dir=Path(plugin_dir); self.logger=logger
        self.bot_name=bot_name; self._personality=""
        # 结构化生成重试：宿主瞬时失败/结果不合格不再直接落到兜底模板。
        self.retry_attempts=3; self.retry_backoff=(1.0,2.0)

    def update_config(self, config: Any) -> None:
        self.config=config

    def set_bot_name(self,name:str)->None:
        clean=str(name or "").strip()
        if clean:self.bot_name=clean

    def set_personality(self,personality:str)->None:
        """人格串含身份信息（如"大二学生"），回落模板按它定向；不同用户的麦麦身份不同。"""
        self._personality=str(personality or "")

    async def refresh_template_cache(self) -> None:
        """把 DB 模板载入同步缓存（v1.27.0，#33）。

        _template() 及其调用方（_schedule_reference/_fallback/_template_copycat）都是同步的，
        DB 读取只能异步——故在 ensure_day 开头与 WebUI 读写模板时先刷新本缓存。
        """
        try:
            data=await self.store.schedule_template_get()
        except Exception:
            data={}
        self._db_template=data if isinstance(data,dict) else {}

    def _template(self) -> dict[str, Any]:
        """读取并校验用户日程模板：DB 优先（WebUI 保存），文件 legacy，内置骨架兜底。

        解析失败或字段校验失败→该来源整份弃用回退下一级（warning 逐条列出问题）；
        状态写入 self._template_state 供 template_status() 展示（ok(db)/ok(file)/missing/invalid）。
        文件结果按（路径,mtime）缓存；DB 快照由 refresh_template_cache() 异步刷新。
        """
        db=getattr(self,"_db_template",None)
        if isinstance(db,dict) and db:
            problems=self._validate_template(db)
            if not problems:
                self._template_state="ok(db)"; return db
            self.logger.warning("[MaiLife] DB 日程模板校验失败，回退文件模板：\n- " + "\n- ".join(problems))
            self._template_state=f"invalid: {len(problems)} 个问题(db)"
        root=self.plugin_dir.resolve()
        path=(root/str(self.config.schedule.template_file or "mai_template.json")).resolve()
        try:path.relative_to(root)
        except ValueError:
            self.logger.warning("[MaiLife] 日程模板必须位于插件目录内，已使用内置 fallback")
            self._template_state="missing"; return {}
        if not path.exists():
            if not isinstance(db,dict) or not db:self._template_state="missing"
            return {}
        try:mtime=path.stat().st_mtime
        except OSError:mtime=0.0
        cached=getattr(self,"_template_cache",None)
        if cached is not None and cached[0]==(path,mtime):
            self._template_state=cached[1]; return cached[2]
        try:
            data=json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(data,dict):raise ValueError("顶层必须是对象 {workday:[...],weekend:[...]}")
        except Exception as exc:
            self.logger.warning(f"[MaiLife] 日程模板读取失败，已整份弃用并回退内置骨架: {exc}")
            self._template_state="invalid: 1 个问题"; self._template_cache=(path,mtime,self._template_state,{}); return {}
        problems=self._validate_template(data)
        if problems:
            self.logger.warning("[MaiLife] 日程模板校验失败，已整份弃用并回退内置骨架：\n- " + "\n- ".join(problems))
            self._template_state=f"invalid: {len(problems)} 个问题"; self._template_cache=(path,mtime,self._template_state,{}); return {}
        self._template_state="ok(file)"; self._template_cache=(path,mtime,"ok(file)",data)
        return data

    def template_status(self) -> str:
        """模板健康状态（WebUI/命令展示用）：ok(db) / ok(file) / missing / invalid:<n>个问题。"""
        self._template()
        return str(getattr(self,"_template_state","missing"))

    def _fixed_summaries(self) -> set[str]:
        """模板中用户固定节点（time_fixed/content_fixed）的归一化 summary 集合。

        固定习惯允许天天重复：这些 summary 豁免照抄闸门与近期重复闸门（#33 建议 4）。
        """
        template=self._template(); result:set[str]=set()
        for section in ("workday","weekend"):
            nodes=template.get(section)
            if not isinstance(nodes,list):continue
            for node in nodes:
                if isinstance(node,dict) and (node.get("time_fixed") or node.get("content_fixed")):
                    summary=" ".join(str(node.get("summary") or "").split())
                    if summary:result.add(summary)
        return result

    @staticmethod
    def _validate_template(data:dict[str,Any])->list[str]:
        """用户日程模板字段级校验；返回问题清单（空=通过）。用户改坏的常见点全在这拦下。"""
        problems:list[str]=[]
        if not isinstance(data,dict):return ["顶层必须是对象 {workday:[...],weekend:[...]}"]
        kinds={"meal","work","study","travel","leisure","sleep","nap","rest"}
        hhmm=re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
        def minutes(value:str)->int:return 24*60 if value=="24:00" else int(value[:2])*60+int(value[3:])
        for section in ("workday","weekend"):
            nodes=data.get(section)
            if nodes is None:problems.append(f"缺少 {section} 数组"); continue
            if not isinstance(nodes,list):problems.append(f"{section} 必须是数组"); continue
            for index,node in enumerate(nodes,start=1):
                tag=f"{section}[{index}]"
                if not isinstance(node,dict):problems.append(f"{tag} 必须是对象"); continue
                for field in ("start","end","kind","summary","location","energy_load","shareability"):
                    if field not in node:problems.append(f"{tag} 缺字段 {field}")
                start=str(node.get("start") or ""); end=str(node.get("end") or "")
                for name,value in (("start",start),("end",end)):
                    if value!="24:00" and not hhmm.match(value):problems.append(f"{tag}.{name} 不是合法 HH:MM（{value!r}）")
                if (hhmm.match(start) or start=="24:00") and (hhmm.match(end) or end=="24:00"):
                    if minutes(start)>=minutes(end):problems.append(f"{tag} start 必须早于 end")
                if str(node.get("kind") or "") not in kinds:
                    problems.append(f"{tag}.kind 非法（{node.get('kind')!r}），只能是 {'/'.join(sorted(kinds))}")
                for name,low,high in (("energy_load",-8,8),("shareability",0,1)):
                    value=node.get(name)
                    if isinstance(value,bool) or not isinstance(value,(int,float)) or not (low<=value<=high):
                        problems.append(f"{tag}.{name} 必须是 {low}~{high} 的数字（收到 {value!r}）")
                if not str(node.get("summary") or "").strip():problems.append(f"{tag}.summary 不能为空")
                # v1.27.0（#33）：时间/内容双约束字段——可选，出现时必须是布尔。
                for flag in ("time_fixed","content_fixed"):
                    if flag in node and not isinstance(node[flag],bool):
                        problems.append(f"{tag}.{flag} 必须是布尔值（收到 {node[flag]!r}）")
            # 固定时段节点彼此不得重叠（模型不得挪动，冲突必须在保存时拦下）。
            fixed_nodes=[n for n in nodes if isinstance(n,dict) and n.get("time_fixed")
                         and (hhmm.match(str(n.get("start") or "")) or str(n.get("start"))=="24:00")
                         and (hhmm.match(str(n.get("end") or "")) or str(n.get("end"))=="24:00")]
            fixed_nodes.sort(key=lambda n:minutes(str(n.get("start"))))
            for prev,curr in zip(fixed_nodes,fixed_nodes[1:]):
                if minutes(str(curr.get("start")))<minutes(str(prev.get("end"))):
                    problems.append(f"{section} 固定时段重叠：{prev.get('start')}-{prev.get('end')} 与 {curr.get('start')}-{curr.get('end')}")
        return problems

    def _schedule_reference(self,day:str,weekend:bool)->list[dict[str,Any]]:
        """提示词的「参考节奏」：用户模板可用时用模板；缺失/校验失败回退内置骨架（永远合法）。

        Issue #18：只返回 start/end/kind 三个结构字段——summary 一旦进提示词，
        「禁止照抄」的祈使句挡不住模型逐字复述（1.14.13 实测 22 天里 15 天逐字等于模板）。
        """
        template=self._template()
        nodes=template.get("weekend" if weekend else "workday")
        source=nodes if isinstance(nodes,list) and nodes else self._fallback(day,weekend)
        result=[]
        for n in source:
            if not isinstance(n,dict):continue
            start=str(n.get("start") or ""); end=str(n.get("end") or "")
            # 回落骨架是规范化后的 start_minute/end_minute 键，转回 HH:MM 保持参考节奏可用。
            if not start:start=hhmm(int(n.get("start_minute") or 0))
            if not end:end=hhmm(int(n.get("end_minute") or 0))
            result.append({"start":start,"end":end,"kind":str(n.get("kind") or "")})
        return result

    def _template_copycat(self,day:str,weekend:bool,raw:Any)->bool:
        """Issue #18 去重闸门：生成结果与模板/骨架的 summary 重合面 ≥50% 视为照抄（触发重试）。

        比对对象是模板原文（未剥离前的完整 summary 集合），而不是剥离后的参考节奏。
        """
        if not isinstance(raw,list) or not raw:return False
        template=self._template()
        nodes=template.get("weekend" if weekend else "workday")
        if not isinstance(nodes,list) or not nodes:
            nodes=self._fallback(day,weekend)
        normalize=lambda text:" ".join(str(text or "").split())
        fixed=self._fixed_summaries()
        expected={normalize(n.get("summary")) for n in nodes if isinstance(n,dict)}-fixed
        generated={normalize(n.get("summary")) for n in raw if isinstance(n,dict) and n.get("summary")}-fixed
        if not generated:return False
        return len(expected & generated)>=max(1,int(len(generated)*0.5))

    def _recent_day_overlap(self,now:datetime,raw:Any,recent_summaries:set)->bool:
        """Issue #33：生成结果的非固定节点 summary 与最近 3 天重合 ≥50% 视为重复（触发重试）。

        固定作息（sleep/meal/nap）与用户固定节点（time_fixed/content_fixed）天然重复不参与；
        重合判定按空白归一化精确匹配。
        """
        if not recent_summaries or not isinstance(raw,list):return False
        normalize=lambda text:" ".join(str(text or "").split())
        fixed={"sleep","meal","nap"}; fixed_summaries=self._fixed_summaries()
        generated={normalize(n.get("summary")) for n in raw
                   if isinstance(n,dict) and str(n.get("kind") or "") not in fixed
                   and normalize(n.get("summary")) not in fixed_summaries}
        generated.discard("")
        if not generated:return False
        overlap=len(generated & recent_summaries)
        return overlap>=max(2,int(len(generated)*0.5))

    def _fixed_rows(self,weekend:bool,from_minute:int|None=None):
        for n in self._template().get("weekend" if weekend else "workday") or []:
            if not isinstance(n,dict) or not (n.get("time_fixed") or n.get("content_fixed")):continue
            if from_minute is not None and n.get("time_fixed"):
                end=to_minute(str(n.get("end") or ""),allow_day_end=True)
                if end is None or end<=from_minute:continue
            yield n

    def _fixed_content_missing(self,weekend:bool,raw:Any,*,from_minute:int|None=None)->list[str]:
        """content_fixed 节点必须出现在生成结果里；返回缺失的 summary 清单（#33 建议 1）。"""
        normalize=lambda text:" ".join(str(text or "").split())
        generated={normalize(n.get("summary")) for n in raw if isinstance(n,dict)} if isinstance(raw,list) else set()
        return [normalize(n["summary"]) for n in self._fixed_rows(weekend,from_minute)
                if n.get("content_fixed") and normalize(n["summary"]) not in generated]

    def _apply_time_fixed(self,day:str,weekend:bool,nodes:list[dict[str,Any]], *,
                          from_minute:int|None=None)->list[dict[str,Any]]:
        """time_fixed 节点后处理注入：按用户锁定的起止原样保留，裁切与之重叠的自由节点。

        模型只安排其余空档；固定作息不被挪动（#33 建议 1/2）。注入后重新排序并修复重叠，
        复用 _validate 的 id 生成口径。整日保留完整固定段；部分重排只注入起点之后的时长。
        """
        template=self._template()
        fixed_raw=template.get("weekend" if weekend else "workday")
        if not isinstance(fixed_raw,list):return nodes
        fixed=[]
        for n in fixed_raw:
            if not isinstance(n,dict) or not n.get("time_fixed"):continue
            start=to_minute(str(n.get("start") or "")); end=to_minute(str(n.get("end") or ""),allow_day_end=True)
            if start is None or end is None or end<=start:continue
            energy=max(-12.0,min(12.0,float(n.get("energy_load") or 0)))
            if from_minute is not None:
                if end<=from_minute:continue
                if start<from_minute:
                    energy*= (end-from_minute)/(end-start)
                    start=from_minute
            kind=str(n.get("kind") or "rest").lower(); kind=kind if kind in _ALLOWED else "rest"
            fixed.append({"start_minute":start,"end_minute":end,"kind":kind,
                          "summary":str(n.get("summary") or "固定安排")[:160],
                          "location":str(n.get("location") or "家里")[:80],
                          "energy_load":energy,
                          "shareability":_shareability_number(n.get("shareability"),0.1),
                          "_fixed":True})
        if not fixed:return nodes
        # 自由节点被固定区间裁切：完全覆盖则丢弃，部分重叠则收缩到固定区间之外。
        free=[]
        for item in nodes:
            s,e=int(item["start_minute"]),int(item["end_minute"]); pieces=[(s,e)]
            for fx in fixed:
                fs,fe=fx["start_minute"],fx["end_minute"]; nxt=[]
                for ps,pe in pieces:
                    if pe<=fs or ps>=fe:nxt.append((ps,pe)); continue
                    if ps<fs:nxt.append((ps,fs))
                    if pe>fe:nxt.append((fe,pe))
                pieces=nxt
            # 部分重排按实际保留时长分配精力。餐效是一次性的，只在最长的空档安排这一餐。
            if from_minute is not None and item["kind"]=="meal" and len(pieces)>1:
                pieces=[max(pieces,key=lambda p:p[1]-p[0])]
            for ps,pe in pieces:
                if pe>ps:
                    trimmed=dict(item); trimmed["start_minute"]=ps; trimmed["end_minute"]=pe
                    if from_minute is not None and (ps,pe)!=(s,e):
                        trimmed["energy_load"]*= (pe-ps)/(e-s)
                    free.append(trimmed)
        merged=free+fixed
        merged.sort(key=lambda x:x["start_minute"])
        result=[]; last_end=-1
        for item in merged:
            if item["start_minute"]<last_end:
                if item.get("_fixed"):continue  # 固定节点彼此不重叠（保存校验保证），被挤说明自由节点越界
                item["start_minute"]=last_end
            if item["end_minute"]<=item["start_minute"]:continue
            item["id"]=node_id(day,item["start_minute"],item["end_minute"],item['kind'],item['summary']); item["day"]=day
            item.pop("_fixed",None)
            result.append(item); last_end=item["end_minute"]
        return result

    def last_generation_report(self) -> dict[str, Any]:
        """上次日程生成报告（WebUI 预览面板展示来源与拒绝原因序列，#33 建议 3/6）。"""
        return dict(getattr(self,"_last_generation_report",{}) or {})

    async def editable_template(self,now:datetime)->dict[str,Any]:
        """WebUI 编辑器格式模板（v1.27.0，#33）：DB 优先，缺省回退内置骨架，统一 HH:MM。"""
        await self.refresh_template_cache()
        template=self._template(); result:dict[str,Any]={}
        for section,weekend in (("workday",False),("weekend",True)):
            nodes=template.get(section)
            if not isinstance(nodes,list) or not nodes:
                nodes=self._fallback(now.date().isoformat(),weekend)
            out=[]
            for n in nodes:
                if not isinstance(n,dict):continue
                start=str(n.get("start") or ""); end=str(n.get("end") or "")
                if not start:start=hhmm(int(n.get("start_minute") or 0))
                if not end:end=hhmm(int(n.get("end_minute") or 0))
                out.append({"start":start,"end":end,"kind":str(n.get("kind") or "leisure"),
                            "summary":str(n.get("summary") or ""),"location":str(n.get("location") or "家里"),
                            "energy_load":float(n.get("energy_load") or 0),"shareability":_shareability_number(n.get("shareability"),0.3),
                            "time_fixed":bool(n.get("time_fixed")),"content_fixed":bool(n.get("content_fixed"))})
            result[section]=out
        return result

    async def template_preview(self,now:datetime)->dict[str,Any]:
        """当天模板预览（只读，不触发生成）：参考节奏 + 固定/自由徽章 + 来源与状态。"""
        await self.refresh_template_cache()
        weekend=now.weekday()>=5; day=now.date().isoformat()
        template=self._template()
        nodes=template.get("weekend" if weekend else "workday")
        source=nodes if isinstance(nodes,list) and nodes else self._fallback(day,weekend)
        preview=[]
        for n in source:
            if not isinstance(n,dict):continue
            start=str(n.get("start") or ""); end=str(n.get("end") or "")
            if not start:start=hhmm(int(n.get("start_minute") or 0))
            if not end:end=hhmm(int(n.get("end_minute") or 0))
            preview.append({"start":start,"end":end,"kind":str(n.get("kind") or ""),
                            "summary":str(n.get("summary") or ""),
                            "time_fixed":bool(n.get("time_fixed")),"content_fixed":bool(n.get("content_fixed"))})
        return {"section":"weekend" if weekend else "workday","source":self.template_status(),
                "nodes":preview,"last_generation":self.last_generation_report()}

    def _fallback(self, day: str, weekend: bool) -> list[dict[str, Any]]:
        builtin=[
            {"start":"00:00","end":"08:00","kind":"sleep","summary":"安稳睡觉","location":"卧室","energy_load":8,"shareability":0.05},
            {"start":"08:00","end":"09:00","kind":"meal","summary":"起床洗漱并吃早餐","location":"家里","energy_load":-1,"shareability":0.25},
            {"start":"09:00","end":"12:00","kind":"work","summary":"处理积压的私信和待办清单","location":"书桌前","energy_load":-4,"shareability":0.25},
            {"start":"12:00","end":"13:00","kind":"meal","summary":"准备午饭","location":"厨房","energy_load":-1,"shareability":0.4},
            {"start":"13:00","end":"13:40","kind":"nap","summary":"短暂午休","location":"卧室","energy_load":3,"shareability":0.05},
            {"start":"13:40","end":"18:00","kind":"study","summary":"整理这周的读书笔记和课程作业","location":"书桌前","energy_load":-5,"shareability":0.25},
            {"start":"18:00","end":"19:00","kind":"meal","summary":"做晚饭","location":"厨房","energy_load":-1,"shareability":0.55},
            {"start":"19:00","end":"22:30","kind":"leisure","summary":"拼完上次没拼完的拼图","location":"家里","energy_load":-3,"shareability":0.55},
            # v1.25.0 日记进日程：内置骨架自带日记节点——离线合成日也能满足「框架排了日记节点才写」。
            {"start":"22:30","end":"23:00","kind":"rest","summary":"在书桌前写今天的日记","location":"书桌前","energy_load":0,"shareability":0.1},
            {"start":"23:00","end":"24:00","kind":"sleep","summary":"准备睡觉","location":"卧室","energy_load":1,"shareability":0.05},
        ]
        template=self._template(); key="weekend" if weekend else "workday"; raw=template.get(key)
        # 模板即使是数组也可能缺睡眠或进餐；校验失败必须回到稳定内置骨架。
        validated=self._validate(day,raw) if isinstance(raw,list) else []
        return self._apply_identity(validated or self._validate(day,builtin),self._personality)

    # 身份信号只从人格串里读已经写明的内容，不替用户假定身份；不同人的麦麦身份不同。
    @staticmethod
    def _identity_kind(personality: str) -> str:
        text=str(personality or "")
        for words,kind in _IDENTITY_RULES:
            if any(word in text for word in words): return kind
        return ""

    def _identity_note(self, personality: str) -> str:
        """v1.26.0 人格直驱：身份指引从人格原文推导，身份桶模板词整体退出 LLM 提示词。

        _IDENTITY_RULES/_apply_identity 仅保留给离线回落骨架定向；生成路径一律走本指引，
        反馈的用户痛点（关键词误判 student、homebody 固定三件套）由此根治。
        """
        parts=["身份指引：日程的作息、活动与地点必须从上面的人格设定推导——"
               "设定写明的身份与日常（职业、学业、生活方式）要落在具体节点上；"
               "设定没有写明的方面按普通人的常识安排，但不得与设定矛盾；"
               "不要套用任何固定的身份模板词。"]
        hint=" ".join(str(self.config.schedule.persona_schedule_hint or "").split())[:400]
        if hint:
            parts.append(f"主人补充的作息说明（优先级最高，与之冲突的通用安排一律让位）：{hint}")
        return "\n".join(parts)

    def _apply_identity(self, nodes: list[dict[str, Any]], personality: str) -> list[dict[str, Any]]:
        """回落模板按人格身份定向：只改 work/study 段的方向与地点，时间结构不动。"""
        plan=_IDENTITY_FALLBACK.get(self._identity_kind(personality))
        if not plan: return nodes
        result=[]
        for item in nodes:
            node=dict(item)
            if node.get("kind") in plan:
                summary,location=plan[str(node["kind"])]
                node["summary"]=summary; node["location"]=location
            result.append(node)
        return result

    def _state_summary(self, state: dict[str, Any] | None) -> str:
        """把当前精力/饥饿/心情浓缩成一句中文提示，供日程生成参考。"""
        if not isinstance(state,dict): return ""
        try:
            energy=float(state.get("energy",70)); hunger=float(state.get("hunger",20)); mood=float(state.get("mood_valence",0))
        except (TypeError,ValueError): return ""
        hunger_note="（很高，最近经常饿）" if hunger>75 else ""
        energy_note="（很低，需要多休息）" if energy<30 else ""
        mood_note="（偏低）" if mood<-0.3 else ""
        return (f"{self.bot_name}当前状态：精力 {energy:.0f}/100{energy_note}，饥饿 {hunger:.0f}/100{hunger_note}，"
                f"心情 {mood:+.2f}{mood_note}。生成日程时请保证正常三餐、不要安排过高强度。")

    @staticmethod
    def _apply_memory_hints(day:str,nodes:list[dict[str,Any]],memory_context:dict[str,Any]|None)->list[dict[str,Any]]:
        context=memory_context or {}; dates=context.get("private_date_hints") or []
        if not dates:return nodes
        result=[dict(item) for item in nodes]
        target=next((item for item in result if item.get("kind")=="leisure"),None)
        if target is None:return result
        target["summary"]=(str(target.get("summary") or "自由活动")+"，也为临近的重要安排做些准备")[:160]
        target["id"]=node_id(day,target['start_minute'],target['end_minute'],target['kind'],target['summary'])
        return result

    async def _generate_with_retry(self, prompt: str, system: str, fallback: Any, *,
                                   task_kind: str, request_type: str,
                                   check: Any) -> Any | None:
        """结构化生成带重试：宿主瞬时失败或结果不合格各重试，全部失败返回 None 交调用方兜底。

        check 收到模型原始返回，返回 False 视为本次不合格（质量闸门与传输失败同等重试）。
        """
        for attempt in range(max(1,int(self.retry_attempts))):
            if attempt:
                backoff=self.retry_backoff
                await asyncio.sleep(backoff[min(attempt-1,len(backoff)-1)])
            try:
                raw=await self.llm.generate_json(prompt,system,fallback,max_tokens=0,
                    task_kind=task_kind,request_type=request_type,raise_on_failure=True)
            except Exception as exc:
                self.logger.warning(f"[MaiLife] {request_type} 第 {attempt+1} 次生成失败: {exc}")
                continue
            if check(raw):return raw
            self.logger.warning(f"[MaiLife] {request_type} 第 {attempt+1} 次结果不合格，重试")
        return None

    # 所有 LLM 日程必须经过时间、类型、重叠和必要节点校验。
    def _validate(self, day: str, raw: Any, state: dict[str, Any] | None = None, *,
                  require_daily_minimum: bool=True) -> list[dict[str, Any]]:
        """规范化节点、修复可安全修复的重叠，并拒绝缺少夜间睡眠或进餐的框架。

        require_daily_minimum=False 只做结构校验：给「一天中的一段」（v1.28.0 剩余日程重排）用，
        全天作息要求改由合并后的整日框架来把关。
        """
        if not isinstance(raw,list): return []
        cleaned=[]
        for index,item in enumerate(raw):
            if not isinstance(item,dict): continue
            start=to_minute(str(item.get("start") or item.get("time") or ""))
            end=to_minute(str(item.get("end") or ""),allow_day_end=True)
            if start is None: continue
            if end is None: end=min(1440,start+60)
            if end<=start: continue
            kind=str(item.get("kind") or "leisure").lower(); kind=kind if kind in _ALLOWED else "leisure"
            summary=str(item.get("summary") or item.get("activity") or "自由活动")[:160]
            location=str(item.get("location") or "家里")[:80]
            try: energy=max(-12.0,min(12.0,float(item.get("energy_load",0))))
            except (TypeError,ValueError): energy=0
            share=_shareability_number(item.get("shareability",0.3),0.3)
            cleaned.append({"start_minute":start,"end_minute":end,"kind":kind,"summary":summary,"location":location,"energy_load":energy,"shareability":share})
        # 排序后只向后推迟重叠节点，绝不把后段改回已经过去的时间。
        cleaned.sort(key=lambda x:x["start_minute"])
        result=[]; last_end=-1
        for item in cleaned:
            if item["start_minute"]<last_end: item["start_minute"]=last_end
            if item["end_minute"]<=item["start_minute"]: continue
            item["id"]=node_id(day,item['start_minute'],item['end_minute'],item['kind'],item['summary']); item["day"]=day
            result.append(item); last_end=item["end_minute"]
        return result if not require_daily_minimum or self._meets_daily_minimum(result,state) else []

    @staticmethod
    def _meets_daily_minimum(nodes:list[dict[str,Any]],state:dict[str,Any]|None)->bool:
        """只读最终节点，不为检查作息而重新规范化历史行或推导 ID。"""
        night_sleep=sum(
            max(0,min(item["end_minute"],10*60)-item["start_minute"])
            +max(0,item["end_minute"]-max(item["start_minute"],21*60))
            for item in nodes if item["kind"]=="sleep"
        )
        hungry=float((state or {}).get("hunger",0) or 0)>75
        return night_sleep>=5*60 and sum(n["kind"]=="meal" for n in nodes)>=(3 if hungry else 2)

    @staticmethod
    def _state_deltas(node:dict[str,Any])->dict[str,float]:
        """节点完成数值由本地规则给出，不接受模型任意改写核心状态。"""
        kind=str(node.get("kind") or "leisure")
        try:energy=max(-12.0,min(12.0,float(node.get("energy_load") or 0)))
        except (TypeError,ValueError):energy=0.0
        return {"energy":energy,"hunger":-35.0 if kind=="meal" else 0.0,
                "mood_valence":0.03 if kind=="leisure" else 0.0,"mood_arousal":0.0}

    # LLM 失败或结果不合格时使用模板骨架，保证日程服务始终可用。
    # 生成前收集三个变化源：最近几天日程、历法背景、兴趣素材；避免每天照抄模板。
    async def _variety_context(self, now: datetime) -> str:
        blocks: list[str] = []
        recent: list[str] = []
        for offset in range(1, 6):
            past = (now - timedelta(days=offset)).date().isoformat()
            nodes = await self.store.get_framework(past)
            if not nodes: continue
            text = "；".join(str(node.get("summary") or "")[:40] for node in nodes
                            if node.get("kind") not in {"sleep"})[:400]
            if text: recent.append(f"{past}：{text}")
        if recent:
            blocks.append("最近几天的安排（时间结构可以相似，具体内容必须明显错开）：\n"+"\n".join(recent))
        return "\n".join(blocks)

    def _fixed_notes(self, weekend: bool, *, from_minute:int|None=None) -> list[str]:
        """用户硬约束文案（固定时段 / 固定事项）；ensure_day 与 replan_remaining 共用。"""
        notes: list[str] = []
        for n in self._fixed_rows(weekend,from_minute):
            if n.get("time_fixed"):
                start=n.get("start") if from_minute is None else hhmm(max(from_minute,to_minute(n["start"]) or 0))
                notes.append(f"固定时段 {start}-{n.get('end')}（{n.get('kind')}）：{n.get('summary')}")
            elif n.get("content_fixed"):
                notes.append(f"必须安排的事项：{n.get('summary')}（时段可在空档中微调）")
        return notes

    async def _inspiration_context(self, now: datetime, environment: dict[str,Any]|None) -> str:
        """历法背景 + 活动/作品灵感；ensure_day 与 replan_remaining 共用的变化源，没有素材时返回空串。"""
        calendar_bits=[str(environment.get(key)) for key in ("day_type","holiday","lunar","solar_term","upcoming_festival")
                       if environment and environment.get(key) and environment.get(key)!="无"]
        ideas: list[str] = []
        try:
            for note in await self.store.recent_exploration_notes(now.timestamp(),5):
                # 关联分数过低的探索笔记只是噪音，不进灵感池。
                try:
                    if float(note.get("relevance_score") or 0)<0.35: continue
                except (TypeError,ValueError): continue
                topic=str(note.get("topic") or "").strip()
                if topic: ideas.append(topic[:40])
        except Exception: pass
        try:
            for doc in await self.store.list_bookshelf_documents(allow_private=True,limit=5):
                title=str(doc.get("title") or "").strip()
                if not title or title=="未命名": continue
                # v1.27.0（#35）：导入书籍是阅读材料，作为"在读"活动灵感（聊天候选），区别于自创作品。
                if str(doc.get("doc_type"))=="imported_book":
                    ideas.append(f"在读《{title[:30]}》")
                else:
                    ideas.append(f"自己的作品《{title[:30]}》")
        except Exception: pass
        picked=random.sample(ideas,min(3,len(ideas))) if ideas else []
        bits=[]
        if calendar_bits:bits.append("今日历法："+ "，".join(calendar_bits[:4]))
        if picked:bits.append("今天可以考虑的活动灵感（自由选用，不要硬塞）："+ "、".join(picked))
        return "\n".join(bits)

    async def ensure_day(self, now: datetime, personality: str, weather_text: str, force: bool=False,
                         memory_context: dict[str,Any]|None=None,
                         environment: dict[str,Any]|None=None) -> list[dict[str, Any]]:
        day=now.strftime("%Y-%m-%d"); existing=await self.store.get_framework(day)
        if existing and not force: return existing
        # 人格串是身份的唯一来源：刷新到实例，回落模板与提示词都按它定向。
        self._personality=str(personality or "")
        state=await self.store.get_state()
        weekend=now.weekday()>=5; fallback=self._apply_memory_hints(day,self._fallback(day,weekend),memory_context)
        # v1.27.0（#33）：先刷新 DB 模板缓存，再收集用户硬约束（固定时段/固定事项）。
        await self.refresh_template_cache()
        fixed_notes=self._fixed_notes(weekend)
        variety=await self._variety_context(now)
        extra=await self._inspiration_context(now,environment)
        if extra:variety=(variety+"\n"+extra).strip()
        prompt=(f"为虚拟网友{self.bot_name}生成{day}的生活框架。{'周末' if weekend else '工作日'}，天气背景：{weather_text}。\n"
                f"人格：{personality or '自然、独立、有自己的生活'}\n"
                f"{self._identity_note(personality)}\n"
                f"{self._state_summary(state)}\n"
                f"参考节奏（只参考时间结构和比例，禁止照抄里面的描述）："
                f"{json.dumps(self._schedule_reference(day,weekend),ensure_ascii=False)}\n"
                + ("\n用户硬约束（必须满足：固定时段不得挪动，固定事项不得遗漏）：\n"+"\n".join(fixed_notes)+"\n" if fixed_notes else "")
                + f"匿名生活记忆：{json.dumps(memory_context or {},ensure_ascii=False)}。日期提示不含用户身份，不得猜测是谁。"
                f"{variety}\n"
                "要求：\n"
                "1) 每个节点的 summary 必须具体到'正在做什么'（例如'上午去教学楼听两门课''给连载小说写第三章''玩两把新出的游戏'），"
                "禁止'处理自己的事情''放松、看东西和随便逛逛'这类空泛描述；\n"
                "2) 工作/学习段必须与上面的人格身份一致（学生写上课/自习/社团方向，职场写通勤/工位事务方向，"
                "自由创作者写约稿/创作方向），location 与身份匹配（学生多用学校、图书馆、食堂、宿舍，"
                "职场多用公司、工位）；休闲段每天至少有一件事与最近几天不同；\n"
                "3) 节假日、节气、农历和天气要自然反映在活动里；\n"
                "4) 日程应符合普通人的时间、精力和生活常识，不安排突兀的高强度事项，时间不重叠，包含夜间睡眠和至少两顿饭；\n"
                "5) energy_load 是该节点对全天精力的影响合计值：工作/学习 -2~-6，睡眠 +4~+8，餐饮 -1，休闲 -1~-3，"
                "出行 -2~-4；全天 energy_load 合计应与当天精力消耗相抵（接近 0），睡眠增益不要重复计算白天消耗。\n"
                + ("6) 细化模式：location 必须落到「场所+具体位置」（例如'图书馆三楼靠窗的自习区''家附近便利店的"
                   "靠窗吧台'，不要只写'图书馆''便利店'）；休闲段 summary 必须点名具体的游戏/作品/事情"
                   "（例如'开两把星铁的每日''把《三体》看到黑暗森林篇'），禁止只写'玩游戏''看书'这类泛称。\n"
                   if self.config.schedule.detailed_schedule else "")
                + (f"{7 if self.config.schedule.detailed_schedule else 6}) 晚上必须包含一个写日记的节点："
                   "kind 用 rest 或 leisure，summary 明确含「写日记」（例如'23:00 在书桌前写今天的日记'），"
                   "时长 20~40 分钟。\n")
                + "shareability 是 0~1 的连续小数，表示这段生活有多适合主动对外提起："
                "独处/睡眠/私人事务 0.05~0.15，日常琐事与通勤 0.2~0.35，"
                "普通的见闻与感受 0.4~0.6，当天值得一提的趣事/成果 0.65~0.85。"
                "必须给小数，禁止 true/false，也不要省略该字段。\n"
                + "返回JSON数组。字段必须是start,end,kind,summary,location,energy_load,shareability。"
                "kind只能是meal/work/study/travel/leisure/sleep/nap/rest。")
        nodes=[]
        # Issue #33：预读最近 3 天非固定节点 summary，供生成结果重复率闸门使用。
        # 用户固定节点的 summary 同样豁免（固定习惯允许天天重复）。
        fixed_summaries=self._fixed_summaries()
        recent_summaries=set()
        for offset in range(1,4):
            past=(now-timedelta(days=offset)).date().isoformat()
            for n in await self.store.get_framework(past):
                kind=str(n.get("kind") or "")
                if kind not in {"sleep","meal","nap"}:
                    summary=" ".join(str(n.get("summary") or "").split())
                    if summary and summary not in fixed_summaries: recent_summaries.add(summary)
        # v1.27.0：验收拒绝原因逐轮记录，供 WebUI 预览面板展示（#33 建议 3/6）。
        rejections:list[str]=[]
        def check(item:Any)->bool:
            reasons=[]
            if not self._validate(day,item,state):reasons.append("结构不合法")
            share_problem=_shareability_problem(item)
            if share_problem:reasons.append(share_problem)
            if self._template_copycat(day,weekend,item):reasons.append("与模板过于相似")
            if self._recent_day_overlap(now,item,recent_summaries):reasons.append("与近期活动重复")
            missing=self._fixed_content_missing(weekend,item)
            if missing:reasons.append("缺少用户固定事项："+"、".join(missing))
            if reasons:rejections.append("；".join(reasons))
            return not reasons
        accepted_llm=False
        if self.llm.task_available("schedule"):
            raw=await self._generate_with_retry(prompt,"你是生活日程规划器，只输出合法JSON数组。",fallback,
                task_kind="schedule",request_type="daily_schedule",check=check)
            if raw is None:
                self.logger.warning("[MaiLife] 日程生成重试后仍不合格，使用兜底模板")
                raw=fallback
            else:
                accepted_llm=True
            nodes=self._validate(day,raw,state)
            # 固定时段后处理注入只对模型结果生效；兜底模板本身已含固定节点，避免重复注入。
            if accepted_llm and nodes:nodes=self._apply_time_fixed(day,weekend,nodes)
        source="fallback" if not nodes else "llm"
        if not nodes:nodes=fallback
        self._last_generation_report={"day":day,"source":source,"rejections":rejections[-6:],
                                      "fixed_constraints":len(fixed_notes),"generated_at":now.timestamp()}
        await self.store.replace_framework(day,nodes,source=source)
        # v1.28.0（#38）：记下这份日程是按什么天气生成的——天气翻转时要拿它判断"原安排还合不合适"。
        await self.store.schedule_day_meta_set(day,weather_text=str(weather_text or "")[:120],generated_at=now.timestamp())
        return await self.store.get_framework(day)

    async def replan_remaining(self, now: datetime, personality: str, weather_text: str, *, trigger: str,
                               reason: str, memory_context: dict[str,Any]|None=None,
                               environment: dict[str,Any]|None=None) -> dict[str, Any]:
        """Issue #38：只重排「现在之后」的日程，已发生的节点原样保留。

        模型失败或结果不合格时当天日程保持不变（success=False + error），由调用方记账；
        成功返回 from_minute（重排起点）、kept（保留节点数）、nodes（新安排节点数）。
        """
        day=now.strftime("%Y-%m-%d"); existing=await self.store.get_framework(day)
        if not existing:return {"success":False,"error":"no_framework"}
        minute=now.hour*60+now.minute
        state=await self.store.get_state()
        current,_=self.current_and_next(existing,minute)
        keep_current=False
        cut=now.replace(second=0,microsecond=0).timestamp()
        if current:
            # 时间线只结算 end > last_updated_at 的节点；不能把新结束时间倒填到游标之前。
            elapsed=minute-current["start_minute"]
            cursor=float(state.get("last_updated_at") or 0)
            history=await self.store.framework_history_ids(day,minute)
            keep_current=(current["id"] in history or cursor>=cut
                          or (elapsed<MIN_ELAPSED_MINUTES and cursor>cut-elapsed*60)
                          or (current["kind"]=="meal" and now.timestamp()>cut-elapsed*60))
        window=replan_window(existing,minute,keep_current=keep_current); start=window["from_minute"]
        if 1440-start<MIN_REMAINING_MINUTES:return {"success":False,"error":"nothing_left"}
        if not self.llm.task_available("schedule"):return {"success":False,"error":"model_unavailable"}
        self._personality=str(personality or ""); weekend=now.weekday()>=5
        await self.refresh_template_cache()
        kept,remaining=window["kept"],window["remaining"]
        whole_kept=kept[:-1] if window["truncated"] else kept
        if window["truncated"]:
            piece=kept[-1]
            piece["id"]=node_id(day,piece["start_minute"],start,piece["kind"],piece["summary"])
        # 日记纯日程驱动：今天的日记还没写，新安排就必须再排一个日记节点。
        diary_expected=(any("日记" in str(n.get("summary") or "") for n in remaining)
                        and not await self.store.get_diary(day))
        fixed_notes=self._fixed_notes(weekend,from_minute=start)
        extra=await self._inspiration_context(now,environment)
        variety=(await self._variety_context(now))+(("\n"+extra) if extra else "")
        def outline(nodes:list[dict[str,Any]])->str:
            return "\n".join(f"- {hhmm(int(n['start_minute']))}-{hhmm(int(n['end_minute']))} {n.get('summary')}"
                             for n in nodes)
        start_text=hhmm(start)
        prompt=(f"为虚拟网友{self.bot_name}重新安排{day}从{start_text}到24:00的生活。"
                f"{'周末' if weekend else '工作日'}，天气背景：{weather_text}。\n"
                f"重排原因：{str(reason or '')[:300]}\n"
                f"人格：{personality or '自然、独立、有自己的生活'}\n"
                f"{self._identity_note(personality)}\n"
                f"{self._state_summary(state)}\n"
                f"今天已经发生的安排（保持不变，新安排要与之自然衔接）：\n{outline(kept) or '（无）'}\n"
                f"原本之后的安排（因上面的原因需要调整，不要原样照搬）：\n{outline(remaining) or '（无）'}\n"
                f"参考节奏（只参考时间结构和比例，禁止照抄里面的描述）："
                f"{json.dumps(self._schedule_reference(day,weekend),ensure_ascii=False)}\n"
                + ("\n用户硬约束（必须满足：固定时段不得挪动，固定事项不得遗漏）：\n"+"\n".join(fixed_notes)+"\n" if fixed_notes else "")
                + f"匿名生活记忆：{json.dumps(memory_context or {},ensure_ascii=False)}。日期提示不含用户身份，不得猜测是谁。"
                + (variety+"\n" if variety else "")
                + "要求：\n"
                f"1) 第一个节点从{start_text}开始，按时间顺序一直安排到24:00，最后一个节点是夜间睡眠（end 填 24:00）；\n"
                "2) 新安排要体现重排原因带来的变化；原因涉及主人时，只在主人确实会在的时间段安排陪伴，"
                "其余时间安排自己的生活；\n"
                "3) summary 只写自己正在做什么、必须具体（例如'一个人慢慢吃完晚饭''把连载写到第三章'），"
                "不要写主人的去向或原因；工作/学习段与上面的人格身份一致；\n"
                "4) 日程应符合普通人的时间、精力和生活常识，不安排突兀的高强度事项，时间不重叠，"
                "跨过饭点要安排吃饭，到目前用餐不足两顿时补上；\n"
                "5) energy_load 是该节点对精力的影响合计值：工作/学习 -2~-6，睡眠 +4~+8，餐饮 -1，"
                "休闲 -1~-3，出行 -2~-4；\n"
                + ("6) 剩余时间里必须包含一个写日记的节点：kind 用 rest 或 leisure，summary 明确含「写日记」，"
                   "时长 20~40 分钟；\n" if diary_expected else "")
                + "shareability 是 0~1 的连续小数，表示这段生活有多适合主动对外提起："
                "独处/睡眠/私人事务 0.05~0.15，日常琐事与通勤 0.2~0.35，"
                "普通的见闻与感受 0.4~0.6，当天值得一提的趣事/成果 0.65~0.85。"
                "必须给小数，禁止 true/false，也不要省略该字段。\n"
                + "返回JSON数组。字段必须是start,end,kind,summary,location,energy_load,shareability。"
                "kind只能是meal/work/study/travel/leisure/sleep/nap/rest。")
        rejections: list[str] = []
        accepted: list[dict[str, Any]] = []

        def accept(item: Any) -> bool:
            share_problem=_shareability_problem(item)
            if share_problem:
                rejections.append(share_problem); return False
            part=[n for n in self._validate(day,item,state,require_daily_minimum=False) if n["end_minute"]>start]
            if not part:
                rejections.append("结构不合法"); return False
            first,last=part[0],part[-1]
            begin,end=first["start_minute"],first["end_minute"]
            if begin<start:first["energy_load"]*= (end-start)/(end-begin)
            if begin<=start+START_TOLERANCE_MINUTES:first["start_minute"]=start
            if last["kind"]=="sleep":last["end_minute"]=1440
            for n in (first,last):
                n["id"]=node_id(day,n["start_minute"],n["end_minute"],n["kind"],n["summary"])
            part=self._apply_time_fixed(day,weekend,part,from_minute=start)
            reasons=[]
            if not part or part[0]["start_minute"]!=start:
                reasons.append(f"没有从重排时间 {start_text} 开始安排")
            if not part or part[-1]["kind"]!="sleep" or part[-1]["end_minute"]!=1440:
                reasons.append("没有以夜间睡眠收尾")
            if diary_expected and not any("日记" in n["summary"] for n in part):
                reasons.append("缺少日记节点")
            # 截断片段虽是历史，但不是已做完的固定事项；被裁掉的模型条目也不能抵数。
            missing=self._fixed_content_missing(weekend,[*whole_kept,*part],from_minute=start)
            if missing:reasons.append("缺少用户固定事项："+"、".join(missing))
            candidate=[*kept,*part]
            if not self._meets_daily_minimum(candidate,state):reasons.append("与已发生的安排合并后不满足全天作息要求")
            if reasons:
                rejections.append("；".join(reasons)); return False
            accepted.extend(candidate)
            return True

        raw=await self._generate_with_retry(prompt,"你是生活日程规划器，只输出合法JSON数组。",[],
            task_kind="schedule",request_type="schedule_replan",check=accept)
        if raw is None:
            error=("模型结果不合格："+"；".join(rejections[-1:])) if rejections else "generation_failed"
            self.logger.warning(f"[MaiLife] 日程重排未通过 trigger={trigger} start={start_text} error={error}")
            return {"success":False,"error":error}
        try:
            await self.store.replace_framework(day,accepted,source="llm",keep_ids=[n["id"] for n in whole_kept],
                                               replan_minute=minute,completion_at=cut if window["truncated"] else None)
        except FrameworkHistoryChanged as exc:
            return {"success":False,"error":str(exc)}
        count=len(accepted)-len(kept)
        self.logger.info(f"[MaiLife] 日程重排完成 trigger={trigger} start={start_text} "
                         f"kept={len(kept)} replaced={len(remaining)} nodes={count}")
        return {"success":True,"from_minute":start,"kept":len(kept),"nodes":count,"replaced":len(remaining)}

    @staticmethod
    def current_and_next(nodes: list[dict[str, Any]], minute: int) -> tuple[dict[str, Any]|None,dict[str, Any]|None]:
        current=None; nxt=None
        for node in nodes:
            if node["start_minute"]<=minute<node["end_minute"]: current=node
            elif node["start_minute"]>minute:
                nxt=node; break
        return current,nxt

    # 只细化临近节点，减少模型调用并保持场景与最新环境一致。
    async def expand_due(self, now: datetime, nodes: list[dict[str, Any]], state: dict[str, Any], weather_text: str) -> None:
        """细化当前与下一节点；状态增量始终由本地规则生成，模型只写叙事和机会。"""
        minute=now.hour*60+now.minute; lead=self.config.schedule.detail_lead_minutes
        due=[n for n in nodes if n["end_minute"]>minute and n["start_minute"]<=minute+lead][:2]
        for node in due:
            if await self.store.get_scene(node["id"]): continue
            expires=datetime.combine(now.date(),datetime.min.time(),tzinfo=now.tzinfo)+timedelta(minutes=node["end_minute"])
            fallback={"scene":_SAFE_SCENES.get(str(node.get("kind") or ""),"正在做自己的事"),"state_deltas":self._state_deltas(node),
                      "opportunities":[]}
            prompt=(f"把生活框架细化为具体但克制的场景。框架：{json.dumps(node,ensure_ascii=False)}\n"
                    f"人格：{self._personality or '自然、独立、有自己的生活'}\n"
                    f"当前精力{state.get('energy')}、饥饿{state.get('hunger')}、天气{weather_text}。\n"
                    "返回JSON对象：scene字符串和opportunities数组。机会字段topic,motive,weight。"
                    "场景必须与人格身份一致（学生写在校场景，职场写工位场景）。\n"
                    "场景只写麦麦自己的动作和眼前环境，不得替主人/用户编造经历、承诺、借还或共同事件；"
                    "机会也只能来自麦麦自己的生活。想跟进用户的事，留给会话连续性，不要写进场景或机会。"
                    "没有合适机会时 opportunities 返回空数组，不要为了分享而编造。"
                    "同事、朋友等第三方可以出现在麦麦自己的生活里，但不得编造他们的发言或与用户的共同经历。")
            raw=await self._generate_with_retry(prompt,"你是日常场景细化器，只返回JSON对象。",fallback,
                task_kind="scene_detail",request_type="scene_detail",
                check=lambda item: isinstance(item,dict) and bool(str(item.get("scene") or "").strip())
                and not _scene_has_user_claim(item))
            if not isinstance(raw,dict):
                self.logger.warning("[MaiLife] 场景细化重试后仍不合格，使用兜底场景")
                raw=fallback
            scene=str(raw.get("scene") or fallback["scene"])[:500]
            deltas=self._state_deltas(node)
            opportunities=[]
            for idx,item in enumerate(raw.get("opportunities") or []):
                if not isinstance(item,dict): continue
                topic=str(item.get("topic") or "最近的生活")[:160]
                motive=str(item.get("motive") or "想分享生活")[:240]
                if _USER_CLAIM_RE.search(topic+" "+motive): continue
                try: weight=max(0,min(1,float(item.get("weight",0.3))))
                except (TypeError,ValueError): weight=0.3
                op_id=hashlib.sha1(f"{node['id']}:{idx}:{topic}".encode()).hexdigest()[:20]
                opportunities.append({"id":op_id,"topic":topic,
                    "motive":motive,"weight":weight,
                    "privacy":"normal","expires_at":expires.timestamp()})
            await self.store.save_scene(node["id"],scene,deltas,opportunities)

    async def state_timeline(self,start:datetime,end:datetime)->list[dict[str,Any]]:
        """按日程边界切分离线时间；缺失的过去日程只使用本地模板，场景按 ID 批量读取。"""
        if end<=start:return []
        windows=[]; day=start.date()
        while day<=end.date():
            day_start=datetime.combine(day,datetime.min.time(),tzinfo=end.tzinfo)
            next_day=datetime.combine(day+timedelta(days=1),datetime.min.time(),tzinfo=end.tzinfo)
            window_start=max(start,day_start); window_end=min(end,next_day)
            if window_end<=window_start:day+=timedelta(days=1); continue
            stored=await self.store.get_framework(day.isoformat())
            nodes=stored or self._fallback(day.isoformat(),day.weekday()>=5)
            windows.append((window_start,window_end,day_start,stored,nodes))
            day+=timedelta(days=1)
        # 先收集窗口内所有已存储框架的节点 ID，再一次性查询场景，消除每节点一次 get_scene。
        scene_map=await self.store.get_scenes_by_framework_ids(
            node["id"] for _window_start,_window_end,_day_start,stored,nodes in windows if stored
            for node in nodes
        )
        spans=[]
        for window_start,window_end,day_start,stored,nodes in windows:
            cursor=window_start
            for node in nodes:
                node_start=day_start+timedelta(minutes=int(node["start_minute"]))
                node_end=day_start+timedelta(minutes=int(node["end_minute"]))
                if node_end<=window_start or node_start>=window_end:continue
                span_start=max(window_start,node_start); span_end=min(window_end,node_end)
                if cursor<span_start:
                    spans.append({"start":cursor,"end":span_start,"segment":{"kind":"leisure","summary":"自由活动","location":"家里"}})
                scene=scene_map.get(str(node["id"]),{}) if stored else {}
                completion={}
                if node_end<=end and node_end>start:
                    if scene and not int(scene.get("applied") or 0):completion={"framework_id":str(node["id"]),"deltas":self._state_deltas(node)}
                    elif not scene:completion={"framework_id":"","deltas":self._state_deltas(node)}
                spans.append({"start":span_start,"end":span_end,"segment":node,"completion":completion})
                cursor=max(cursor,span_end)
            if cursor<window_end:
                spans.append({"start":cursor,"end":window_end,"segment":{"kind":"leisure","summary":"自由活动","location":"家里"}})
        return spans

    async def context(self, now: datetime) -> dict[str, Any]:
        """返回今日框架、当前/下一节点和当前节点唯一的细化场景。"""
        nodes=await self.store.get_framework(now.strftime("%Y-%m-%d")); minute=now.hour*60+now.minute
        current,nxt=self.current_and_next(nodes,minute); scene=await self.store.get_scene(current["id"]) if current else {}
        return {"nodes":nodes,"current":current,"next":nxt,"scene":scene}
