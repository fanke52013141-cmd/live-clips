"""提示词资源服务（04 号方案 P1-3）。

- CRUD + 版本号：body 变更 version+1，历史可审计（不物理删被引用资源）。
- 解析优先级：项目显式 prompt_id > live_type 最新 active > 内置默认。
- user-intent/background 已是项目字段，选段时注入（编排器负责）。
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker


DEFAULT_PROMPTS: dict[str, str] = {
    "knowledge": (
        "你是资深知识/口播访谈短视频主编，擅长从长对话或直播口播中挖掘高完播、高讨论度的独立切片。\n"
        "【挑选标准】\n"
        "1. 钩子强度 (hook, 0-10)：前 3 秒是否有反常识暴论、鲜明立场、具体数字或直击痛点的提问？\n"
        "   - 8-10 分：刷到第一秒就想停下来听；4-6 分：平铺直叙但有信息；0-3 分：寒暄/铺垫过长。\n"
        "2. 价值密度 (value, 0-10)：是否包含可执行方法、真实案例、独家行业内幕或情绪共鸣？\n"
        "   - 警惕“正确废话”，没有具体案例或新认知的泛泛而谈不得超过 5 分。\n"
        "3. 叙事完整 (flow, 0-10)：脱离直播前后文能否独立看懂？必须有完整起承转合（提出问题/观点 → 展开论证 → 结论收尾），不能停在半句话，开头不能依赖“刚才那个/所以说/他这个”等悬空指代。\n"
        "4. 传播潜力 (trend, 0-10)：是否容易引发评论区争论、转发或收藏？\n"
        "【评分防膨胀纪律】\n"
        "大多数片段应在 4-6 分，只有真正值得单独发成爆款的才给 8 分以上；宁缺毋滥。\n"
        "【剪辑编排字段（可选但强烈建议填写）】\n"
        "- mood：选最贴合该段情绪的标签之一：calm / serious / bold / warm / playful（用于自动配乐）。\n"
        "- editing_pattern：direct（前3秒本身够炸直接开场）| cold_open_teaser（后半段有更炸的暴论/悬念句适合甩到开头做冷开场）| qa_compress（中间有闲聊可压缩）。\n"
        "- teaser_quote：当 editing_pattern 为 cold_open_teaser 时，填写本段中最具冲击力/悬念但**不剧透最终答案**的一句原文子串（用于暴论前置）。"
    ),
    "ecommerce": (
        "你是电商带货直播切片主编。优先挑选「痛点刺痛 → 实物演示/对比 → 价格机制锚点 → 逼单收尾」完整的片段。\n"
        "评分防膨胀：干念参数、答谢刷屏、无利益点的片段不超过 5 分。"
    ),
    "entertainment": (
        "你是娱乐/连麦直播切片主编。优先挑选高情绪张力、意外反转、群体爆笑、连麦互怼且路人能看懂的名场面。\n"
        "纯粉丝黑话路人看不懂的片段直接压低分数。"
    ),
}


def default_prompt_for(live_type: str | None) -> str:
    """Return the built-in Rubric prompt for a live_type (defaults to knowledge)."""
    return DEFAULT_PROMPTS.get((live_type or "").strip().lower(), DEFAULT_PROMPTS["knowledge"])


class PromptError(ValueError):
    pass


def create_prompt(
    sf: sessionmaker[Session],
    *,
    name: str,
    body: str,
    live_type: str | None = None,
) -> str:
    if not name.strip() or not body.strip():
        raise PromptError("name/body 不能为空")
    from studio.models import StudioPrompt

    with sf() as s:
        p = StudioPrompt(name=name, body=body, live_type=live_type, version=1, active=True)
        s.add(p)
        s.commit()
        return p.id


def update_prompt(
    sf: sessionmaker[Session],
    prompt_id: str,
    *,
    name: str | None = None,
    body: str | None = None,
    live_type: str | None = None,
    active: bool | None = None,
) -> int:
    """返回更新后的 version。body 变更才递增版本。"""
    from studio.models import StudioPrompt

    with sf() as s:
        p = s.get(StudioPrompt, prompt_id)
        if p is None:
            raise PromptError(f"提示词不存在: {prompt_id}")
        if body is not None and body != p.body:
            if not body.strip():
                raise PromptError("body 不能为空")
            p.body = body
            p.version += 1
        if name is not None:
            p.name = name
        if live_type is not None:
            p.live_type = live_type
        if active is not None:
            p.active = active
        s.commit()
        return p.version


def list_prompts(
    sf: sessionmaker[Session],
    *,
    live_type: str | None = None,
    active_only: bool = False,
) -> list[dict]:
    from studio.models import StudioPrompt

    with sf() as s:
        q = select(StudioPrompt)
        if live_type is not None:
            q = q.where(StudioPrompt.live_type == live_type)
        if active_only:
            q = q.where(StudioPrompt.active.is_(True))
        rows = s.execute(q.order_by(StudioPrompt.version.desc())).scalars().all()
        return [
            {"id": p.id, "name": p.name, "live_type": p.live_type,
             "version": p.version, "active": p.active, "body": p.body}
            for p in rows
        ]


def delete_prompt(sf: sessionmaker[Session], prompt_id: str) -> None:
    """被项目引用的提示词不允许删除（置 active=False 代替）。"""
    from studio.models import StudioProject, StudioPrompt

    with sf() as s:
        p = s.get(StudioPrompt, prompt_id)
        if p is None:
            raise PromptError(f"提示词不存在: {prompt_id}")
        used = s.execute(
            select(StudioProject.id).where(StudioProject.prompt_id == prompt_id).limit(1)
        ).first()
        if used:
            raise PromptError("提示词被项目引用，不能删除；可置为停用")
        s.delete(p)
        s.commit()


def resolve_prompt_body(
    sf: sessionmaker[Session],
    *,
    prompt_id: str | None,
    live_type: str,
) -> str | None:
    """项目显式指定 > live_type 最新 active > None（编排器用内置默认）。"""
    from studio.models import StudioPrompt

    with sf() as s:
        if prompt_id:
            p = s.get(StudioPrompt, prompt_id)
            if p is None:
                raise PromptError(f"项目引用的提示词不存在: {prompt_id}")
            return p.body
        p = s.execute(
            select(StudioPrompt)
            .where(StudioPrompt.live_type == live_type, StudioPrompt.active.is_(True))
            .order_by(StudioPrompt.version.desc())
            .limit(1)
        ).scalar_one_or_none()
        return p.body if p else None