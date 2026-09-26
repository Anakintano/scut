"""Quota accounting: a pending array remainder is one squeue row but many jobs."""
from __future__ import annotations

import pytest

from scut.submit import _array_task_count


@pytest.mark.parametrize("job_id, expected", [
    (662099, 1),
    ("662100_351", 1),
    ("662100_[352-467%256]", 116),
    ("7_[1,3,5-7]", 5),
    ("8_[0-10:2]", 6),
])
def test_array_task_count(job_id, expected):
    assert _array_task_count(job_id) == expected
