"""Verify that installed distributions satisfy requirements.txt.

Uses distribution metadata (importlib.metadata) rather than module names, so a
package whose import name differs from its distribution name is still checked
correctly. Standard library only; no third-party dependency is added.

Exit code 0 means every applicable requirement is installed and satisfied.
Exit code 1 means pip install is required.
"""
import os
import platform
import re
import sys
from importlib import metadata

REQUIREMENTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "requirements.txt")
NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(.*)$")
SPEC = re.compile(r"(===|==|!=|~=|>=|<=|>|<)\s*([A-Za-z0-9_.*+!-]+)")


def version_key(text):
    """Order release segments; pre-release suffixes sort before the release."""
    value = text.strip().split("+", 1)[0]
    match = re.match(r"^(\d+(?:\.\d+)*)(.*)$", value)
    if not match:
        return ((), value)
    release = tuple(int(part) for part in match.group(1).split("."))
    suffix = match.group(2).lower()
    if not suffix:
        stage = 2
    elif suffix.startswith(("a", "b")) or suffix.startswith("rc"):
        stage = 1
    elif suffix.startswith(".dev"):
        stage = 0
    else:
        stage = 2
    return (release, stage)


def compare(left, right):
    """Return -1, 0 or 1 comparing two version strings."""
    left_release, left_stage = version_key(left)
    right_release, right_stage = version_key(right)
    width = max(len(left_release), len(right_release))
    left_release = left_release + (0,) * (width - len(left_release))
    right_release = right_release + (0,) * (width - len(right_release))
    if left_release != right_release:
        return -1 if left_release < right_release else 1
    if left_stage != right_stage:
        return -1 if left_stage < right_stage else 1
    return 0


def satisfied(installed, operator, wanted):
    if wanted.endswith(".*") and operator in ("==", "!="):
        prefix = tuple(int(part) for part in wanted[:-2].split(".") if part.isdigit())
        release = version_key(installed)[0][: len(prefix)]
        match = release == prefix
        return match if operator == "==" else not match
    result = compare(installed, wanted)
    if operator == "==":
        return result == 0
    if operator == "!=":
        return result != 0
    if operator == ">=":
        return result >= 0
    if operator == "<=":
        return result <= 0
    if operator == ">":
        return result > 0
    if operator == "<":
        return result < 0
    if operator == "~=":
        # Compatible release: same leading segment, not lower than the pin.
        parts = wanted.split(".")
        if len(parts) < 2:
            return result == 0
        upper = ".".join(parts[:-1])
        if result < 0:
            return False
        upper_key = tuple(int(part) for part in upper.split(".") if part.isdigit())
        release = version_key(installed)[0]
        padded = release + (0,) * (len(upper_key) - len(release))
        return padded[: len(upper_key)] == upper_key
    return False


def marker_applies(expression):
    """Evaluate an environment marker; unknown markers are treated as applicable."""
    namespace = {
        "sys_platform": sys.platform,
        "platform_system": platform.system(),
        "platform_machine": platform.machine(),
        "os_name": os.name,
        "python_version": ".".join(platform.python_version_tuple()[:2]),
        "python_full_version": platform.python_version(),
        "implementation_name": sys.implementation.name,
        "platform_python_implementation": platform.python_implementation(),
        "extra": "",
    }
    try:
        return bool(eval(expression, {"__builtins__": {}}, namespace))  # noqa: S307 - fixed namespace
    except Exception:
        return True


def requirements():
    try:
        with open(REQUIREMENTS, encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError as error:
        print(f"无法读取 requirements.txt：{error}")
        return None
    parsed = []
    for line in lines:
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        expression = ""
        if ";" in line:
            line, expression = line.split(";", 1)
            expression = expression.strip()
        match = NAME.match(line)
        if not match:
            continue
        name, spec = match.group(1), match.group(2).strip()
        parsed.append((name, SPEC.findall(spec), expression))
    return parsed


def main():
    parsed = requirements()
    if parsed is None:
        return 1
    problems = []
    for name, specs, expression in parsed:
        if expression and not marker_applies(expression):
            continue
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            problems.append(f"{name}: 未安装")
            continue
        for operator, wanted in specs:
            if not satisfied(installed, operator, wanted):
                problems.append(f"{name}: 已安装 {installed}，要求 {operator}{wanted}")
                break
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
