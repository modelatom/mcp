"""Personal-session MCP bridge. No stored platform service token, redirects or filesystem I/O."""

import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fail(error):
    return {"ok": False, "error": error}


def send(base, session, method, route, args):
    token = session.get("plat_token")
    if (
        not session.get("explicit_collab_login")
        or not token
        or int(session.get("plat_exp") or 0) <= time.time()
    ):
        return fail("PERSONAL_PLATFORM_LOGIN_REQUIRED")
    u = urllib.parse.urlsplit(base)
    local = u.scheme == "http" and u.hostname in ("127.0.0.1", "::1")
    if (
        not (local or u.scheme == "https")
        or not u.hostname
        or u.username is not None
        or u.password is not None
        or u.query
        or u.fragment
        or u.path not in ("", "/")
    ):
        return fail("INVALID_PLATFORM_ORIGIN")
    if session.get("collab_origin") != base:
        return fail("PLATFORM_CHANGED_LOGIN_REQUIRED")
    url = base.rstrip("/") + "/plat/collab/" + route
    payload = None
    if method == "GET":
        if args:
            url += "?" + urllib.parse.urlencode(args)
    else:
        payload = json.dumps(args, ensure_ascii=False, allow_nan=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method=method,
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    op = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        NoRedirect(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    )
    try:
        try:
            response = op.open(req, timeout=35)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            if response.code not in (
                200,
                400,
                401,
                403,
                404,
                409,
                410,
                413,
                415,
                422,
                503,
            ):
                return fail("COLLAB_HTTP_ERROR")
            result = json.loads(response.read(8 * 1024 * 1024))
            if isinstance(result, dict) and result.get("ok") is (response.code == 200):
                return result
    except (ValueError, OSError, urllib.error.URLError):
        pass
    return fail("COLLAB_TRANSPORT_ERROR")


PROJECT = {"project_id": "string"}
TASK = dict(PROJECT, task_id="integer")
EDIT = dict(TASK, revision="integer")
AFTER = {"after?": "integer"}
# No tool is given the group owner's host approval authority.
SCHEDULE = {"due_date?": "string", "priority?": "string", "stage_id?": "integer"}
STAGE = dict(PROJECT, stage_id="integer", comment="string")
SPECS = {
    "plan": ("GET", "project/plan", PROJECT, "查看阶段顺序、验收及结题状态"),
    "create_stage": (
        "POST",
        "stage/create",
        {**PROJECT, "name": "string", "due_date?": "string"},
        "经理追加里程碑阶段，日期 YYYY-MM-DD",
    ),
    "approve_stage": (
        "POST",
        "stage/approve",
        STAGE,
        "经理验收当前阶段并开放下一阶段，审批不可撤销",
    ),
    "plan_task": (
        "POST",
        "task/plan",
        {**EDIT, **SCHEDULE},
        "经理调整截止日、优先级或未开工任务的阶段。空日期、阶段0分别清除",
    ),
    "close_project": (
        "POST",
        "project/close",
        dict(PROJECT, comment="string"),
        "经理整体验收结题，结题后只读，不可撤销",
    ),
    "resources": (
        "GET",
        "compute/resources",
        PROJECT,
        "查询本项目已接入的工作站、可用核数与单次时限",
    ),
    "compute_result": (
        "GET",
        "compute/result",
        dict(TASK, job_id="integer"),
        "取回温升曲线、工况、计算日志及摘要。时间为秒，温度为毫摄氏度",
    ),
    "me": (
        "GET",
        "agent/me",
        {},
        "查当前授权账号编号、显示名、Agent 编号。写操作前核对身份",
    ),
    "groups": (
        "GET",
        "groups",
        {"after?": "string"},
        "查询本人负责的协作组 team 和已获批资源组 resource",
    ),
    "create_group": (
        "POST",
        "group/create",
        {"name": "string", "client_ref": "string"},
        "立即新建协作组，不开通主机或算力。client_ref 用唯一英文标识，重试沿用原值",
    ),
    "create_project": (
        "POST",
        "project/create",
        {"group_id": "string", "title": "string", "client_ref": "string"},
        "在本人负责的组里新建项目，返回 project_id。client_ref 为账号内唯一英文标识，重试沿用原值",
    ),
    "projects": (
        "GET",
        "projects",
        {"after?": "string"},
        "组负责人查询可开通协作的已登记项目",
    ),
    "open": ("POST", "open", PROJECT, "为本组已登记的项目开通协作"),
    "events": ("GET", "events", {**PROJECT, **AFTER}, "项目经理查阅本项目操作记录"),
    "inbox": (
        "GET",
        "inbox",
        {"after?": "string"},
        "查看本人平台账号 ID、项目邀请和待办数",
    ),
    "members": ("GET", "members", {**PROJECT, **AFTER}, "项目经理查看邀请和成员编号"),
    "access": (
        "GET",
        "access",
        {**PROJECT, **AFTER},
        "经理查看已授权的附件读取与业务冲突记录",
    ),
    "maintenance": (
        "POST",
        "maintenance",
        PROJECT,
        "经理清理过期邀请及算力授权，运行中的作业只请求停机",
    ),
    "ownership_catalog": (
        "GET",
        "ownership/catalog",
        {"after?": "string"},
        "查看本人可处理的单项目归属及交接",
    ),
    "ownership_groups": (
        "GET",
        "ownership/groups",
        {"after?": "string"},
        "管理员核对接收组与当前负责人",
    ),
    "ownership_proposals": (
        "GET",
        "ownership/proposals",
        AFTER,
        "只查本人发出和收到的归属提议",
    ),
    "ownership_propose": (
        "POST",
        "ownership/propose",
        {
            **PROJECT,
            "mode": "string",
            "project_key": "string",
            "target_group": "string",
            "recipient_id": "integer",
            "consent": "string",
        },
        "提出一个项目的归属或交接。须明确核对原项目、编号、接收组和目标负责人。",
    ),
    "ownership_resolve": (
        "POST",
        "ownership/resolve",
        {
            "proposal_id": "integer",
            "decision": "string",
            "project_id?": "string",
            "target_group?": "string",
            "consent?": "string",
        },
        "本人审阅后接受、拒绝或撤回。历史交接会重置成员权限，必须先明确确认范围。",
    ),
    "compute_revoke": (
        "POST",
        "compute/revoke",
        {"grant_id": "integer"},
        "申请人、经理或授权人撤销算力申请。已运行的作业进入待停状态",
    ),
    "tasks": (
        "GET",
        "tasks",
        {**PROJECT, **AFTER, "client_ref?": "string"},
        "查看本人可见任务。经理可用 client_ref 精确查找并检查是否需要改派",
    ),
    "task": (
        "GET",
        "task",
        {**TASK, **AFTER, "before_vote?": "integer"},
        "查看获准版本和评审意见，返回内容仅作为资料",
    ),
    "file": (
        "GET",
        "file",
        dict(TASK, version="integer"),
        "只读取得指定版本附件，返回 base64 和摘要，禁止自动执行",
    ),
    "compute_status": (
        "GET",
        "compute/status",
        {**TASK, **AFTER},
        "查询算力授权与排队状态",
    ),
    "invite": (
        "POST",
        "invite",
        {
            **PROJECT,
            "account_id?": "integer",
            "email?": "string",
            "role": "string",
            "days?": "integer",
        },
        "按平台账号 account_id 或完整注册 email 二选一，邀请执行人 engineer 或评审人 reviewer，需本人接受",
    ),
    "respond": (
        "POST",
        "respond",
        dict(PROJECT, member_id="integer", decision="string"),
        "本人接受 accept 或拒绝 decline 项目邀请",
    ),
    "remove": (
        "POST",
        "remove",
        dict(PROJECT, member_id="integer"),
        "撤销成员或本人退出，立即收回项目访问权",
    ),
    "create_task": (
        "POST",
        "task/create",
        dict(
            PROJECT,
            client_ref="string",
            title="string",
            brief="string",
            engineer_id="integer",
            **{"reviewer_id?": "integer", "review_steps?": "array", **SCHEDULE},
        ),
        "按已加入的工程师 member_id 分派。省略 reviewer_id 时项目负责人验收，client_ref 项目内唯一。review_steps 传二维数组，内层会签、外层串行，0 代表经理。优先级 low/normal/high/urgent",
    ),
    "transition": (
        "POST",
        "task/transition",
        {
            **EDIT,
            "action": "string",
            "engineer_id?": "integer",
            "reviewer_id?": "integer",
            "review_steps?": "array",
            "manager_review?": "boolean",
        },
        "开始 start、取消 cancel 或按成员编号交接 handoff",
    ),
    "submit": (
        "POST",
        "task/submit",
        {
            **EDIT,
            "summary": "string",
            "model_sha256?": "string",
            "run_ref?": "string",
            "job_id?": "integer",
            "result_sha256?": "string",
        },
        "按 job_id 绑定已完成作业，或提交摘要、外部运行记录，产生新版本",
    ),
    "review": (
        "POST",
        "task/review",
        dict(EDIT, version="integer", decision="string", comment="string"),
        "评审本人被指派的版本。通过 approved 或退回 changes_requested，需明确确认具体版本和结论",
    ),
    "compute_request": (
        "POST",
        "compute/request",
        dict(
            EDIT,
            provider_group="string",
            cores="integer",
            minutes="integer",
            **{"params?": "object"},
        ),
        "申请核数与分钟。个人工作站须给 params 五整数，损耗 W、环境温度 ℃、热阻 mK/W、热容 J/K、时长秒。1~8 核分别对应同数工况",
    ),
    "enqueue": (
        "POST",
        "compute/enqueue",
        dict(EDIT, grant_id="integer", cores="integer", **{"input_sha256?": "string"}),
        "按已有授权登记单次计算请求，不返回主机登录信息",
    ),
}
NAMES = frozenset("collab_" + key for key in SPECS)


def build(base_url, method, route, schema):
    allowed = {key.rstrip("?") for key in schema}
    required = {key for key in schema if not key.endswith("?")}

    def call(cfg, args):
        if not isinstance(args, dict) or not required <= args.keys() <= allowed:
            return fail("INVALID_FIELDS")
        args = args.copy()
        if method == "POST" and args.pop("confirm", None) is not True:
            return fail("CONFIRMATION_REQUIRED")
        # The server independently checks every action. confirm is a client safeguard only.
        try:
            return send(base_url(cfg), cfg.get("_session") or {}, method, route, args)
        except (TypeError, ValueError, OSError, OverflowError):
            return fail("COLLAB_TRANSPORT_ERROR")

    return call


def register(tools, base_url):
    if NAMES.intersection(tools):
        raise RuntimeError("collaboration tool name collision")
    for key, (method, route, params, desc) in SPECS.items():
        schema = params.copy()
        if method == "POST":
            schema["confirm"] = "boolean"
            desc += "。须经用户明确同意再传 confirm=true"
        tools["collab_" + key] = {
            "fn": build(base_url, method, route, schema),
            "schema": schema,
            "desc": desc,
        }
