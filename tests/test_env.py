import sys


def test_runs_on_python_312():
    # PLAN.md §2: Python 3.12 (pinned so pyodbc/OCR wheels exist for every dependency)
    assert sys.version_info[:2] == (3, 12)
