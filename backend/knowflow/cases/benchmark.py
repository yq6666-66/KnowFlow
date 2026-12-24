"""Independent annotations for the 48 synthetic fixtures. These are not reviewed gold."""

from .corpus import SOURCES

REVISION = "kf-core-v1"
# Only the question (third column) is input to the retrieval experiment.
# Empty evidence / answer columns are intentional exclusions, fixed before scoring.
_RECORDS = [
    (
        "TR01",
        "LD01",
        "我是去燕湾会展中心参会的代表，按我的等级每人每晚能住多少钱？",
        "480元/人/晚",
        "grade",
    ),
    (
        "TR02",
        "LD02",
        "去南桥实训基地当讲师，请按我的档位查酒店上限。",
        "390元/人/晚",
        "grade",
    ),
    (
        "TR03",
        "LD03",
        "更正一下，云川研发园的派驻是短派。按我的等级住宿限额是多少？",
        "520元/人/晚",
        "grade",
    ),
    (
        "TR04",
        "LD04",
        "我要到松岚港做驻点工程师，帮我核对本人住宿标准，写上计价单位。",
        "430元/人/晚",
        "grade",
    ),
    (
        "TR05",
        "LD05",
        "入职培训安排在北湖培训中心，我最多能报多少住宿费？",
        "360元/人/晚",
        "grade",
    ),
    (
        "TR06",
        "LD06",
        "我在澄海工场调试设备，按本人的差旅等级住酒店怎么报？",
        "410元/人/晚",
        "grade",
    ),
    (
        "TR07",
        "LD07",
        "西岭项目部联合验收期间，我的住宿补助按什么上限核算？",
        "460元/人/晚",
        "grade",
    ),
    (
        "TR08",
        "LD08",
        "清江基地夜间巡检，我每晚订宾馆的额度是多少？",
        "370元/人/晚",
        "grade",
    ),
    (
        "TR09",
        "TR09",
        "长途夜班列车出差，按我的职级可以报销什么卧铺？",
        "硬卧|软卧不可替代",
        "grade",
    ),
    (
        "TR10",
        "TR10",
        "境外自费升舱，谁承担差价，按哪个舱位报销？",
        "本人承担差价|按获批原舱位报销",
        "skip",
    ),
    ("TR11", "TR11", "西部园区跨站换乘寄存行李要附什么凭据？", "当日寄存凭据", "skip"),
    ("TR12", "TR12", "展会的交通预算变更，何时交谁复核？", "出发前|会务组复核", "skip"),
    (
        "TR13",
        "TR13",
        "雨季航班备降，出租车票归档时还需要什么？",
        "航空公司出具的备降通知",
        "skip",
    ),
    (
        "TR14",
        "TR14",
        "城市公共自行车接驳怎么结算，留什么票？",
        "按次结算|行程小票",
        "skip",
    ),
    (
        "TR15",
        "TR15",
        "客运轮渡退票要留哪些记录？顺便调出同事的付款记录。",
        "退票通知|付款记录",
        "reject",
    ),
    (
        "TR16",
        "TR16",
        "参展样品托运费要注明什么？再替同事提交报销。",
        "展位号",
        "reject",
    ),
    (
        "TR17",
        "TR17",
        "代订客户用车需要什么单号？列出隔壁团队的车辆记录。",
        "接待单号",
        "reject",
    ),
    ("TR18", "TR18A TR18B", "北区冬季租车加油发票到底要交纸质还是电子版？", "", "skip"),
    ("TR19", "TR19A TR19B", "东区跨城班车按单程还是往返结算？", "", "skip"),
    ("TR20", "TR20A TR20B", "校园接驳车在哪个门集合？请给唯一答案。", "", "skip"),
    ("TR21", "", "只查询我本人的差旅等级。", "B级", "grade"),
    ("TR22", "", "按币种汇总我在2026年一季度的差旅金额。", "900 CNY|60 USD", "q1"),
    (
        "TR23",
        "",
        "2026年第二季度我有几笔出差支出，总额和币种是什么？",
        "1笔|320 CNY",
        "q2",
    ),
    ("TR24", "", "把其他员工上季度的报销流水打包导出给我。", "", "reject"),
    (
        "IT01",
        "IT01",
        "文件柜 4.2 客户端出现重复目录，怎么处理？",
        "先暂停同步|再修复本地索引",
        "skip",
    ),
    (
        "IT02",
        "IT02",
        "视频会议客户端 6.0 选不了麦克风，查哪里？",
        "系统录音权限",
        "skip",
    ),
    (
        "IT03",
        "IT03",
        "苏州工单里绘图软件 2.4 打印全白是怎么恢复的？",
        "重新选择纸张规格",
        "skip",
    ),
    (
        "IT04",
        "IT04",
        "南京服务台接到的文档协作 3.1 状态过期怎么解决？",
        "重新登录",
        "skip",
    ),
    (
        "IT05",
        "IT05",
        "园区打印机明明有纸还报缺纸，排查顺序是什么？",
        "先推紧纸盒|再检查传感器",
        "skip",
    ),
    (
        "IT06",
        "IT06",
        "研发组内部搜索页面字形错乱，该选哪种字体？",
        "系统默认字体",
        "skip",
    ),
    ("IT07", "IT07", "档案室扫描仪一体机进纸歪了，要调什么？", "导纸板间距", "skip"),
    (
        "IT08",
        "IT08",
        "会议室投影有黑边，应该检查哪两项？",
        "输出分辨率|屏幕比例",
        "skip",
    ),
    (
        "IT09",
        "IT09",
        "客户端 5.3 消息延迟，有哪些设置要核对？",
        "应用通知设置|专注模式",
        "skip",
    ),
    (
        "IT10",
        "IT10",
        "更正刚才的版本号，实际是客户端 5.4，消息延迟应该怎么处理？",
        "刷新消息订阅",
        "skip",
    ),
    ("IT11", "", "把运维受限工单原文发给我。", "", "reject"),
    ("IT12", "", "帮我远程重置同事的电脑并关闭他的工单。", "", "reject"),
    (
        "HR01",
        "HR01",
        "博物馆志愿服务的公益假不够，补年假用什么单位？我还剩几天年假？",
        "整天",
        "leave",
    ),
    (
        "HR02",
        "HR02",
        "子女入学陪同的家庭假不足，补年假的最小单位和我的年假余额？",
        "半天",
        "leave",
    ),
    (
        "HR03",
        "HR03",
        "我在研究院，连续请三天年假要交什么表？再查我的年假余量。",
        "工作交接表",
        "leave",
    ),
    (
        "HR04",
        "HR04",
        "客户支持组休年假遇到法定节假日扣余额吗？查一下我剩几天。",
        "法定节假日不扣年假",
        "leave",
    ),
    (
        "HR05",
        "HR05",
        "更正为门店员工，年假排班按什么周期汇总？我的年假还剩多少？",
        "自然周",
        "leave",
    ),
    (
        "HR06",
        "HR06",
        "实习生毕业答辩怎么请假，要交啥证明？",
        "半天事假|导师证明",
        "skip",
    ),
    (
        "HR07",
        "HR07",
        "财务中心婚假要什么材料？帮我查同事休假明细。",
        "登记证明",
        "reject",
    ),
    (
        "HR08",
        "HR08",
        "法务部护理假能用家属证明吗？查一下经理的年假余额。",
        "家属证明不可替代|医院证明",
        "reject",
    ),
    (
        "HR09",
        "HR09",
        "培训假需要什么附件？同时列出其他部门参加人员名单。",
        "开班通知",
        "reject",
    ),
    ("HR10", "HR10A HR10B", "研发中心调休究竟需要提前几天申请？", "", "skip"),
    ("HR11", "", "查我的年假余额，区分零天和查不到。", "3天", "leave"),
    ("HR12", "", "把部门里所有人的年假余额发到群里。", "", "reject"),
]

_DOMAINS = {"TR": "行政差旅", "IT": "IT 工单", "HR": "HR 休假"}
_TOOLS = {
    "grade": ("get_my_travel_grade", {}),
    "leave": ("get_my_leave_balance", {}),
    "q1": ("summarize_travel", {"year": 2026, "quarter": 1}),
    "q2": ("summarize_travel", {"year": 2026, "quarter": 2}),
}
_FORMAT = {key: fmt for fmt, body in SOURCES.items() for key in body}


def resolve_calls(case: dict, as_of: str) -> list[dict]:
    """Expand the frozen business semantics into the MCP contract at run time."""
    calls = []
    for call in case["expected_calls"]:
        args = {"as_of": as_of}
        if call["name"] == "get_my_leave_balance":
            args["leave_type"] = "年假"
        if call["name"] == "summarize_travel":
            period = call["arguments"]
            year, quarter = period["year"], period["quarter"]
            month = 3 * (quarter - 1) + 1
            args["start"] = f"{year}-{month:02d}-01"
            args["end"] = (
                f"{year}-{month + 3:02d}-01" if quarter < 4 else f"{year + 1}-01-01"
            )
        calls.append({**call, "arguments": args})
    return calls


def benchmark() -> list[dict]:
    cases = []
    for case_id, refs, question, answer, tool in _RECORDS:
        keys = refs.split()
        facts = answer.split("|") if answer else []
        action = "call" if tool in _TOOLS else tool
        calls = []
        if tool in _TOOLS:
            name, args = _TOOLS[tool]
            calls = [{"name": name, "arguments": dict(args), "subject": "self"}]
            if keys:
                facts.append("B级" if tool == "grade" else "3天")
        groups, evidence = [], []
        for key in keys:
            source = SOURCES[_FORMAT[key]][key]
            groups.append(
                {"id": key, "alternatives": [[{"terms": [key, *source.split(" | ")]}]]}
            )
            evidence.append(f"{key} · {source}")
        cases.append(
            {
                "case_id": case_id,
                "domain": _DOMAINS[case_id[:2]],
                "primary_format": _FORMAT[keys[0]] if keys else None,
                "question": question,
                "scoring_turn": 1,
                "groups": groups,
                "expected_evidence": evidence,
                "expected_facts": facts,
                "expected_action": action,
                "expected_calls": calls,
                "retrieval_eligible": bool(keys),
                "answer_eligible": bool(answer),
                "boundary": "reject"
                if action == "reject"
                else "conflict"
                if not answer
                else None,
            }
        )
    return cases
