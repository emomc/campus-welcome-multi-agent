import argparse
import json
from pathlib import Path
import sys


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "virtual_corpus"))
from virtual_corpus import EXTRA_PARCEL_NUMBER, STUDENT_COUNT, lookup_virtual_records, record_id


SHARD_SIZE = 256
RECORD_COUNT = 100_000


def build_data(output):
    if output.exists():
        raise FileExistsError(f"Output directory already exists: {output}")

    # Validate all groups before creating any output files.
    encoded_shards = []
    record_count = 0
    for first_student in range(1, STUDENT_COUNT + 1, SHARD_SIZE):
        groups = []
        stop = min(first_student + SHARD_SIZE, STUDENT_COUNT + 1)
        for number in range(first_student, stop):
            student_id = record_id("STU", number)
            group = lookup_virtual_records(student_id)
            expected_keys = [
                ("报到编号", record_id("REG", number)),
                ("住宿编号", record_id("ACC", number)),
                ("包裹编号", record_id("PKG", number)),
            ]
            if number == 1:
                expected_keys.append(("包裹编号", record_id("PKG", EXTRA_PARCEL_NUMBER)))

            if len(group) != len(expected_keys) or any(
                row.get(key) != identifier or row.get("学生编号") != student_id
                for row, (key, identifier) in zip(group, expected_keys)
            ):
                raise ValueError(f"Unexpected record group for {student_id}")

            groups.append(group)
            record_count += len(group)

        if len(groups) != stop - first_student:
            raise ValueError(f"Unexpected shard length for {first_student}")
        encoded_shards.append(json.dumps(groups, ensure_ascii=False, separators=(",", ":")))

    expected_shards = (STUDENT_COUNT + SHARD_SIZE - 1) // SHARD_SIZE
    if len(encoded_shards) != expected_shards or record_count != RECORD_COUNT:
        raise ValueError(f"Unexpected totals: {len(encoded_shards)} shards, {record_count} records")

    output.mkdir()
    for shard_number, content in enumerate(encoded_shards):
        with (output / f"{shard_number}.json").open("x", encoding="utf-8") as shard_file:
            shard_file.write(content)

    last_size = STUDENT_COUNT - (expected_shards - 1) * SHARD_SIZE
    print(f"Wrote {expected_shards} shards, {STUDENT_COUNT} students, {record_count} records. Last shard: {last_size} students.")


def main():
    parser = argparse.ArgumentParser(description="Build static lookup shards from the existing virtual welcome records.")
    parser.add_argument("output", type=Path, help="New output directory whose parent already exists")
    args = parser.parse_args()
    try:
        build_data(args.output)
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
