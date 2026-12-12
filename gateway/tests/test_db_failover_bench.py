"""Medición del escenario R1 (ADR 0035): RTO y RPO a partir de las escrituras confirmadas."""

from pathlib import Path
import importlib.util
import sys
import unittest

ROOT = Path(__file__).parents[2]
spec = importlib.util.spec_from_file_location("db_failover", ROOT / "bench" / "db_failover.py")
bench = importlib.util.module_from_spec(spec)
# En Python 3.11, @dataclass busca el módulo en sys.modules: hay que registrarlo antes de cargarlo.
sys.modules["db_failover"] = bench
spec.loader.exec_module(bench)


def acks(*pairs):
    """(id, segundo de confirmación); se envió 5 ms antes."""
    return [bench.Write(i, t - 0.005, t) for i, t in pairs]


class SummaryTests(unittest.TestCase):
    def test_rto_is_the_gap_without_confirmed_writes_around_the_stimulus(self):
        ok = acks((1, 9.90), (2, 9.98), (5, 14.20), (6, 14.25))
        failed = [bench.Failure(3, 10.0, "conexión"), bench.Failure(4, 12.0, "conexión")]
        result = bench.summarize(ok, failed, stimulus_at=10.0, present={1, 2, 5, 6})
        self.assertAlmostEqual(result["rto_s"], 4.22, places=3)
        self.assertAlmostEqual(result["recovered_after_stimulus_s"], 4.20, places=3)
        self.assertEqual(result["rpo_rows"], 0)
        self.assertEqual(result["writes_ok"], 4)
        self.assertEqual(result["writes_failed"], 2)
        self.assertAlmostEqual(result["first_failure_after_stimulus_s"], 0.0, places=3)

    def test_a_write_in_flight_at_the_stimulus_does_not_hide_the_outage(self):
        ok = acks((1, 9.98), (2, 10.01), (3, 15.00), (4, 15.02))
        result = bench.summarize(ok, [], stimulus_at=10.0, present={1, 2, 3, 4})
        self.assertAlmostEqual(result["rto_s"], 4.99, places=3)
        self.assertAlmostEqual(result["recovered_after_stimulus_s"], 5.0, places=3)

    def test_rpo_counts_confirmed_rows_missing_after_recovery(self):
        ok = acks((1, 9.0), (2, 9.5), (3, 12.0))
        result = bench.summarize(ok, [], stimulus_at=10.0, present={1, 3})
        self.assertEqual(result["rpo_rows"], 1)
        self.assertEqual(result["missing_ids"], [2])

    def test_without_recovery_rto_is_none(self):
        ok = acks((1, 9.0), (2, 9.9))
        failed = [bench.Failure(3, 10.1, "x")]
        result = bench.summarize(ok, failed, stimulus_at=10.0, present=None)
        self.assertIsNone(result["rto_s"])
        self.assertIsNone(result["rpo_rows"])
        self.assertFalse(result["recovered"])

    def test_latency_percentiles_before_and_after(self):
        ok = [bench.Write(i, i * 0.1, i * 0.1 + 0.002) for i in range(1, 50)]
        ok += [bench.Write(100 + i, 20 + i * 0.1, 20 + i * 0.1 + 0.004) for i in range(50)]
        result = bench.summarize(ok, [], stimulus_at=10.0, present={w.id for w in ok})
        self.assertAlmostEqual(result["latency_ms_before"]["p50"], 2.0, places=3)
        self.assertAlmostEqual(result["latency_ms_after"]["p95"], 4.0, places=3)


class VerdictTests(unittest.TestCase):
    def test_targets(self):
        good = {"recovered": True, "rto_s": 4.0, "rpo_rows": 0}
        self.assertEqual(bench.verdict(good, max_rto_s=10, max_rpo_rows=0), [])
        slow = {"recovered": True, "rto_s": 12.0, "rpo_rows": 0}
        self.assertEqual(len(bench.verdict(slow, max_rto_s=10, max_rpo_rows=0)), 1)
        lossy = {"recovered": True, "rto_s": 4.0, "rpo_rows": 3}
        self.assertEqual(len(bench.verdict(lossy, max_rto_s=10, max_rpo_rows=0)), 1)
        never = {"recovered": False, "rto_s": None, "rpo_rows": None}
        self.assertEqual(len(bench.verdict(never, max_rto_s=10, max_rpo_rows=0)), 1)


class StimulusTests(unittest.TestCase):
    def test_lost_node_is_a_kill_without_restart(self):
        self.assertEqual(bench.stimulus_command("lost", "tint-postgres"),
                         ["docker", "kill", "--signal", "SIGKILL", "tint-postgres"])

    def test_crash_stops_postgres_immediately_inside_the_container(self):
        cmd = bench.stimulus_command("crash", "tint-postgres")
        self.assertEqual(cmd[:2], ["docker", "exec"])
        self.assertIn("tint-postgres", cmd)
        self.assertIn("pg_ctl", " ".join(cmd))
        self.assertIn("-m immediate", " ".join(cmd))

    def test_unknown_stimulus(self):
        with self.assertRaises(ValueError):
            bench.stimulus_command("meteorito", "x")


if __name__ == "__main__":
    unittest.main()
