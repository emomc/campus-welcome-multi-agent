import re


STUDENT_COUNT = 33333
EXTRA_PARCEL_NUMBER = STUDENT_COUNT + 1
AREAS = ("甲", "乙", "丙", "丁")
REGISTRATION_WINDOWS = (
    "08:30–09:30", "09:30–10:30", "10:30–11:30",
    "13:30–14:30", "14:30–15:30", "15:30–16:30",
)
REGISTRATION_MATERIALS = ("报到凭条、资料袋", "报到凭条、确认单")
INTAKE_TIMES = ("08:15", "12:20", "17:25")
PICKUP_WINDOWS = (
    ("09:00–12:00", "10:15"), ("13:00–16:00", "14:10"), ("14:00–18:00", "15:20"),
)
PARCEL_STATES = ("待入库", "待分拣", "可领取", "已领取")
RECORD_ID = re.compile(r"XN-(STU|REG|ACC|PKG)-([0-9]{5})")
QUESTION_ID = re.compile(
    r"(?<![a-z0-9_-])(XN-(?:STU|REG|ACC|PKG)-[0-9]{5})(?![a-z0-9_-])",
    re.IGNORECASE | re.ASCII,
)


def record_id(prefix, number):
    return f"XN-{prefix}-{number:05d}"


def day_label(number):
    return f"第{number:02d}日"


def student_division(number):
    index = number - 1
    area = AREAS[index % len(AREAS)]
    phase = index // 4 % 3 + 1
    building = index // 12 % 24 + 1
    day = index // 48 % 5 + 1
    return area, f"迎新{area}区", f"第{phase}期", f"{area}区住宿楼{building:02d}栋", day


def registration_record(number):
    area, campus, _, _, day = student_division(number)
    index = number - 1
    desk = index // 8 % 12 + 1
    window = REGISTRATION_WINDOWS[index // 5 % len(REGISTRATION_WINDOWS)]
    materials = REGISTRATION_MATERIALS[index // 7 % len(REGISTRATION_MATERIALS)]
    return {
        "类别": "新生报到",
        "报到编号": record_id("REG", number),
        "学生编号": record_id("STU", number),
        "校园分区": campus,
        "报到地点": f"{area}区迎新服务台{desk:02d}号",
        "报到时段": f"{day_label(day)} {window}",
        "须带材料": materials,
        "办理状态": "待报到",
    }


def accommodation_record(number):
    area, campus, phase, dorm, day = student_division(number)
    desk = (number - 1) // 6 % 6 + 1
    return {
        "类别": "新生住宿",
        "住宿编号": record_id("ACC", number),
        "学生编号": record_id("STU", number),
        "校园分区": campus,
        "住宿分期": phase,
        "宿舍楼栋": dorm,
        "入住办理点": f"{area}区住宿服务台{desk:02d}号",
        "入住办理起始": f"{day_label(day)} 08:30",
        "住宿分配状态": "已分配",
    }


def parcel_record(number):
    student = 1 if number == EXTRA_PARCEL_NUMBER else number
    area, campus, phase, dorm, day = student_division(student)
    index = number - 1
    state_index = (index + index // 4) % len(PARCEL_STATES)
    intake_day = day + index // 12 % 3
    intake_time = INTAKE_TIMES[index // 7 % len(INTAKE_TIMES)]
    pickup_day = day_label(intake_day + 1)
    window, pickup_time = PICKUP_WINDOWS[index // 11 % len(PICKUP_WINDOWS)]
    point = index // 17 % 8 + 1
    can_collect = state_index >= 2
    return {
        "类别": "包裹入库",
        "包裹编号": record_id("PKG", number),
        "学生编号": record_id("STU", student),
        "校园分区": campus,
        "住宿分期": phase,
        "宿舍楼栋": dorm,
        "处理状态": PARCEL_STATES[state_index],
        "入库时间": f"{day_label(intake_day)} {intake_time}" if state_index >= 1 else "待确认",
        "领取点": f"{area}区领取点{point:02d}号" if can_collect else "待安排",
        "领取时段": f"{pickup_day} {window}" if can_collect else "待安排",
        "配送目的楼栋": f"{area}区服务楼{point:02d}栋" if can_collect else "待安排",
        "领取时间": f"{pickup_day} {pickup_time}" if state_index == 3 else "未领取",
    }


def lookup_virtual_records(identifier, scope="all"):
    match = RECORD_ID.fullmatch(identifier.strip().upper()) if isinstance(identifier, str) else None
    if not match:
        return []
    kind, digits = match.groups()
    number = int(digits)
    limit = EXTRA_PARCEL_NUMBER if kind == "PKG" else STUDENT_COUNT
    if not 1 <= number <= limit:
        return []

    records = []
    if kind in ("STU", "REG") and scope in ("all", "registration"):
        records.append(registration_record(number))
    if kind in ("STU", "ACC") and scope in ("all", "accommodation"):
        records.append(accommodation_record(number))
    if kind in ("STU", "PKG") and scope in ("all", "parcel"):
        records.append(parcel_record(number))
        if kind == "STU" and number == 1:
            records.append(parcel_record(EXTRA_PARCEL_NUMBER))
    return records


def answer_virtual_corpus(question, scope="all"):
    if not isinstance(question, str):
        return "no_id", ""
    identifiers = {identifier.upper() for identifier in QUESTION_ID.findall(question)}
    if not identifiers:
        return "no_id", ""
    if len(identifiers) > 1:
        return "multiple_ids", "请一次提供一个完整编号。"
    identifier = identifiers.pop()
    records = lookup_virtual_records(identifier, scope)
    if not records:
        return "not_found", f"未查到 {identifier} 对应的记录。"
    lines = ["｜".join(f"{field}：{value}" for field, value in record.items()) for record in records]
    return "found", "\n".join(lines)


# Bind the original user question and configure a String output named reply.
# Chaoxing uses the reference name INNER_trigger_ques unless an alias is set.
Args = globals().get("Args", object)
Output = globals().get("Output", dict)


async def main(args: Args) -> Output:
    params = args.params
    question = params.get("INNER_trigger_ques", params.get("question", params.get("input")))
    status, reply = answer_virtual_corpus(question, params.get("scope") or "all")
    if status == "no_id" and isinstance(question, str) and "XN-" in question.upper():
        reply = "请提供完整编号，例如 XN-STU-00001。编号末尾应为五位数字。"
    return {"reply": reply}
