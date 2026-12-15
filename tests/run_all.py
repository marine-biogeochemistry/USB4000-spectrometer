"""Run every test script in this folder and report pass/fail."""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TESTS = [
    "test_abs_gui.py",
    "test_auto_exposure.py",
    "test_device_lost.py",
    "test_prompts.py",
    "test_dialogs.py",
    "test_monitor_gui.py",
]


def main():
    failures = []
    for name in TESTS:
        print("=" * 70)
        print(name)
        print("=" * 70)
        result = subprocess.run([sys.executable, os.path.join(HERE, name)],
                                cwd=HERE)
        if result.returncode != 0:
            failures.append(name)
        print()
    print("=" * 70)
    if failures:
        print("FAILED: " + ", ".join(failures))
        return 1
    print("All {} test scripts passed.".format(len(TESTS)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
