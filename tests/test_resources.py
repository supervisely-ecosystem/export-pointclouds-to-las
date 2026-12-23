"""Offline tests of the local disk an export needs."""

import pytest

from src.resources import CELL_BYTES, DiskError, cells_bytes, check_disk


def test_cells_count_each_file_once():
    files = [{"hash": "a", "cells": 10}, {"hash": "b", "cells": 5}, {"hash": "a", "cells": 10}]
    assert cells_bytes(files) == 15 * CELL_BYTES


def test_a_need_beyond_the_free_space_names_both_and_what_to_do():
    check_disk("The export", 1 << 30, 1 << 30, "Choose LAZ")
    with pytest.raises(DiskError, match=r"The export needs 3\.00 GiB of local disk and the task has 1\.50 GiB free\. Choose LAZ"):
        check_disk("The export", 3 << 30, 3 << 29, "Choose LAZ")
