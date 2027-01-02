"""Entrypoint for the installed read-only tool. No caller-supplied paths."""
from pathlib import Path
import json
import sys

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent.parent), str(HERE)]
import project_profile_launch as profile
import revision_reader as reader


def guarded(root, record, request):
    reader.arguments(request)
    def validate():
        if profile.revision_record(root, HERE.parent.parent) != record:
            raise ValueError("Поручение отозвано")
        binding = reader.observe(root, record["repository"])
        if (binding["parent_git"] is not None or binding["target"] != record["target"]
                or binding["parent"] != record["parent"]):
            raise ValueError("Изменился проект")
        return binding

    binding = validate()
    result = reader.read(root, binding, request)
    if validate() != binding:
        raise ValueError("Проект изменился")
    return result


if __name__ == "__main__":
    try:
        if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
            raise ValueError()
        data = sys.stdin.buffer.read(65537)
        if len(data) > 65536:
            raise ValueError()
        row = json.loads(data)
        if set(row) != {"request", "record"}:
            raise ValueError()
        print(json.dumps(guarded(Path.cwd(), row["record"], row["request"])))
    except Exception:
        sys.exit(2)
