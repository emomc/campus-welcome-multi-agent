from asyncio import run
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

from virtual_corpus import answer_virtual_corpus, lookup_virtual_records, main


CORPUS = Path(__file__).resolve().parents[2] / "outputs" / "虚拟迎新资料10万条"
CATEGORIES = (
    ("新生报到", "REG", "报到编号", (8334, 8333, 8333, 8333)),
    ("新生住宿", "ACC", "住宿编号", (8334, 8333, 8333, 8333)),
    ("包裹入库", "PKG", "包裹编号", (8334, 8334, 8333, 8333)),
)


def serialize(row):
    return "|".join(f"{field}={value}" for field, value in row.items())


def verify():
    verified = 0
    rows_by_student = defaultdict(list)
    for category, prefix, primary_key, counts in CATEGORIES:
        sequence = 0
        for volume, expected_lines in enumerate(counts, 1):
            source = CORPUS / f"{category}_{volume:02d}.txt"
            data = source.read_bytes()
            lines = data.decode("utf-8").split("\n")
            assert lines.pop() == "", f"{source.name} must end in a newline"
            assert len(lines) == expected_lines, source.name
            reconstructed = []
            for actual in lines:
                sequence += 1
                identifier = f"XN-{prefix}-{sequence:05d}"
                (row,) = lookup_virtual_records(identifier)
                assert row[primary_key] == identifier, identifier
                line = serialize(row)
                assert actual == line, identifier
                reconstructed.append(line)
                rows_by_student[row["学生编号"]].append(actual)
            assert ("\n".join(reconstructed) + "\n").encode("utf-8") == data, source.name
            verified += len(lines)
            print(f"{source.name}  {len(lines)} rows verified")

    assert verified == 100000 and len(rows_by_student) == 33333
    for identifier, expected in rows_by_student.items():
        assert [serialize(row) for row in lookup_virtual_records(identifier)] == expected, identifier

    student_parcels = lookup_virtual_records("XN-STU-00001", "parcel")
    assert [row["包裹编号"] for row in student_parcels] == ["XN-PKG-00001", "XN-PKG-33334"]
    assert student_parcels[1]["领取时段"] == "第04日 09:00–12:00"
    assert lookup_virtual_records("XN-REG-00001", "parcel") == []
    for invalid in ("", "DEMO-PKG-2601", "XN-PKG-000010", "XN-PKG-00001_extra", "prefix-XN-PKG-00001"):
        assert answer_virtual_corpus(invalid) == ("no_id", ""), invalid
    for missing in ("XN-STU-33334", "XN-REG-33334", "XN-ACC-33334", "XN-PKG-33335", "XN-PKG-00000"):
        assert answer_virtual_corpus(missing)[0] == "not_found", missing
    assert answer_virtual_corpus("查 XN-PKG-00001 和 XN-PKG-33334")[0] == "multiple_ids"
    assert answer_virtual_corpus("查 XN-PKG-33334，确认 xn-pkg-33334")[0] == "found"

    def reply(**params):
        result = run(main(SimpleNamespace(params=params)))
        assert set(result) == {"reply"} and isinstance(result["reply"], str)
        return result["reply"]

    assert "领取时段：第04日 09:00–12:00" in reply(question="查 xn-pkg-33334 的领取时段")
    assert "报到编号：XN-REG-00001" in reply(input="XN-STU-00001", scope="registration")
    assert "住宿编号：XN-ACC-00001" not in reply(input="XN-STU-00001", scope="registration")
    assert reply(question="报到需要带什么？") == ""
    assert "学生编号：XN-STU-00001" in reply(INNER_trigger_ques="请查 XN-STU-00001")
    assert "编号末尾应为五位数字" in reply(INNER_trigger_ques="查询 XN-STU-000010")
    assert reply(question="XN-PKG-33335") == "未查到 XN-PKG-33335 对应的记录。"
    print(f"{verified} source rows matched byte for byte. All {len(rows_by_student)} student lookups passed.")


if __name__ == "__main__":
    verify()
