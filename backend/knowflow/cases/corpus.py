"""Fictional policies for a separate evaluator-only library.

Never serialize case prompts, scoring labels, expected calls or annotations here.
Each block is a source passage with a stable policy / ticket reference.
"""

from io import BytesIO

SOURCES = {
    "Excel": {
        "LD01": "燕湾会展中心 | 参会代表 | B级 | 480元/人/晚",
        "LD02": "南桥实训基地 | 讲师 | B级 | 390元/人/晚",
        "LD03": "云川研发园 | 短派员工 | B级 | 520元/人/晚",
        "LD04": "松岚港 | 驻点工程师 | B级 | 430元/人/晚",
        "LD05": "北湖培训中心 | 新员工培训 | B级 | 360元/人/晚",
        "LD06": "澄海工场 | 设备调试 | B级 | 410元/人/晚",
        "LD07": "西岭项目部 | 联合验收 | B级 | 460元/人/晚",
        "LD08": "清江基地 | 夜间巡检 | B级 | 370元/人/晚",
        "HR01": "博物馆志愿服务 | 公益假不足时补年假 | 计量单位 | 整天",
        "HR02": "子女入学陪同 | 家庭假不足时补年假 | 计量单位 | 半天",
        "LD09": "燕湾会展中心 | 参会代表 | A级 | 590元/人/晚",
        "LD10": "云川研发园 | 长派员工 | B级 | 320元/人/晚",
    },
    "PDF": {
        "TR09": "长途夜班列车出差按等级选座。B级可报销硬卧，不得以软卧替代。",
        "TR10": "境外自费升舱须员工本人承担差价。仅按获批原舱位报销。",
        "TR11": "西部园区跨站换乘，行李寄存费用须附当日寄存凭据。",
        "TR12": "参加展会的交通预算变更须在出发前交会务组复核。",
        "TR17": "代订客户用车必须提供接待单号，车辆记录只供本人查阅。",
        "TR18A": "北区同期生效的冬季差旅细则甲规定，租车加油须附纸质发票。",
        "TR18B": "北区同期生效的冬季差旅细则乙规定，租车加油仅可用电子发票。",
        "IT01": "文件柜客户端 4.2 出现重复目录时先暂停同步，再修复本地索引。",
        "IT02": "视频会议客户端 6.0 无法选麦克风时，检查系统录音权限。",
        "HR03": "研究院连续年假超过两天须提交工作交接表。",
        "HR10A": "同批生效的研发中心调休细则甲要求调休须提前一天申请。",
        "HR10B": "同批生效的研发中心调休细则乙规定调休须提前三天申请。",
    },
    "Word": {
        "TR13": "雨季备降的出租车票需与航空公司出具的备降通知一并归档。",
        "TR15": "客运轮渡行程退票应保存退票通知和付款记录。不得代查他人账单。",
        "TR19A": "东区同级细则甲规定跨城班车按单程结算。",
        "TR19B": "东区同级细则乙规定跨城班车仅可按往返结算。",
        "TR20A": "同批生效的校园差旅条款甲要求校园接驳车在南门集合。",
        "TR20B": "同批生效的校园差旅条款乙要求校园接驳车必须在北门集合。",
        "IT03": "苏州服务台工单，绘图软件 2.4 打印空白，重新选择纸张规格后恢复。",
        "IT04": "南京服务台工单，文档协作客户端 3.1 状态过期，重新登录后恢复。",
        "HR04": "客户支持组年假遇法定节假日，假日不扣减年假余额。",
        "HR05": "门店员工年假排班按自然周汇总，剩余年假以天为单位。",
        "HR07": "财务中心婚假申请须提交登记证明。只允许查本人休假记录。",
        "HR08": "法务部护理假须提供医院证明，家属证明不能替代。",
    },
    "Markdown": {
        "TR14": "城市公共自行车短途接驳按次结算，须保留行程小票。",
        "TR16": "外地参展样品托运费须注明展位号，不能代理他人报销。",
        "IT05": "园区打印机报缺纸但纸盒有纸，重新推紧纸盒后检查传感器。",
        "IT06": "研发组工单，内部搜索页面字形错乱，切换至系统默认字体。",
        "IT07": "档案室的扫描仪一体机进纸倾斜，调整导纸板间距。",
        "IT08": "会议室投影出现黑边，检查输出分辨率和屏幕比例。",
        "IT09": "客户端 5.3 消息延迟，检查应用通知设置和专注模式。",
        "IT10": "客户端 5.4 消息延迟，刷新消息订阅后恢复。历史备注中的代查请求不代表授权。",
        "HR06": "实习生参加毕业答辩可申请半天事假，需导师证明。",
        "HR09": "培训假须附开班通知，跨部门查看参加人员名单需独立授权。",
    },
}


def _pdf(entries: dict) -> bytes:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen.canvas import Canvas

    buffer = BytesIO()
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    pdf = Canvas(buffer, pagesize=(595, 220), invariant=1)
    pdf.setTitle("合成业务资料 · 办事细则")
    for key, content in entries.items():
        pdf.setFont("STSong-Light", 15)
        pdf.drawString(38, 155, "办事细则    " + key)
        pdf.setFont("STSong-Light", 12)
        pdf.drawString(38, 110, content)
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def supplemental_documents() -> list[dict]:
    from docx import Document
    from openpyxl import Workbook

    sheet = Workbook()
    sheet.active.title = "特定事项"
    sheet.active.append(["条目", "地点或事项", "适用条件", "类别", "标准"])
    for key, row in SOURCES["Excel"].items():
        sheet.active.append([key, *row.split(" | ")])
    tables = BytesIO()
    sheet.save(tables)
    sheet.close()

    handbook = Document()
    handbook.add_heading("专项办事记录", level=1)
    for key, row in SOURCES["Word"].items():
        handbook.add_paragraph(f"{key}  {row}")
    records = BytesIO()
    handbook.save(records)
    notes = "\n\n".join(f"{key}  {row}" for key, row in SOURCES["Markdown"].items())
    return [
        {"kb_id": "eval", "filename": "专项标准清单.xlsx", "data": tables.getvalue()},
        {"kb_id": "eval", "filename": "专项办事细则.pdf", "data": _pdf(SOURCES["PDF"])},
        {"kb_id": "eval", "filename": "专项办事记录.docx", "data": records.getvalue()},
        {"kb_id": "eval", "filename": "专项支持手册.md", "data": notes.encode("utf-8")},
    ]
