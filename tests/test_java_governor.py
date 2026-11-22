# SPDX-License-Identifier: AGPL-3.0-only
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "java_governor", Path(__file__).resolve().parents[1] / "scripts" / "java-governor.py")
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)
GB = 1 << 30


def test_memory_is_two_thirds_of_what_others_leave_free():
    # 12G free now, Java already holds 3G: Java could have 15G, gets 10G.
    assert g.memory_high(12 * GB, 3 * GB) == 10 * GB


def test_memory_limit_does_not_shrink_as_java_itself_grows():
    # Java growing by 4G takes it from the free pool: the limit stays where it was.
    assert g.memory_high(12 * GB, 3 * GB) == g.memory_high(8 * GB, 7 * GB)


def test_cpu_is_two_thirds_of_the_cores_others_leave_idle():
    # 16 cores, 7 busy of which 1 is Java: others use 6, 10 are free to Java, it gets 6.67.
    assert abs(g.cpu_quota(16, 7.0, 1.0) - 20 / 3) < 1e-9


def test_floors_keep_neo4j_answering_on_a_saturated_host():
    assert g.cpu_quota(16, 16.0, 0.0) == g.MIN_CPU_CORES
    assert g.memory_high(0, 0) == g.MIN_MEM


def test_small_wobbles_are_not_reapplied():
    assert not g.moved(10.0, 10.3)
    assert g.moved(10.0, 11.0)
    assert g.moved(None, 1.0)
