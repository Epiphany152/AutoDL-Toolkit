"""Check installed distributions against the project's PEP 508 requirements."""
from importlib import metadata
from pathlib import Path
import sys

REQUIREMENTS = Path(__file__).with_name("requirements.txt")


def version_key(text):
    from packaging.version import Version
    return Version(text)


def compare(left, right):
    left, right = version_key(left), version_key(right)
    return (left > right) - (left < right)


def satisfied(installed, operator, wanted):
    from packaging.specifiers import Specifier
    return Specifier(operator + wanted).contains(version_key(installed))


def main():
    try:
        from packaging.requirements import InvalidRequirement, Requirement
        from packaging.version import InvalidVersion
    except ImportError:
        # A new virtual environment installs requirements before checking again.
        print("缺少 packaging，请安装项目依赖。")
        return 1
    try:
        lines = Path(REQUIREMENTS).read_text(encoding="utf-8").splitlines()
    except OSError as error:
        print(f"无法读取 requirements.txt：{error}")
        return 1
    problems = []
    for line in lines:
        line = line.partition("#")[0].strip()
        if not line:
            continue
        try:
            requirement = Requirement(line)
            if requirement.marker and not requirement.marker.evaluate():
                continue
            installed = metadata.version(requirement.name)
            if not requirement.specifier.contains(version_key(installed)):
                problems.append(f"{requirement.name}: 已安装 {installed}，要求 {requirement.specifier}")
        except metadata.PackageNotFoundError:
            problems.append(f"{requirement.name}: 未安装")
        except (InvalidRequirement, InvalidVersion) as error:
            problems.append(f"依赖版本或声明无效：{error}")
    for problem in problems:
        print(problem)
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(main())
