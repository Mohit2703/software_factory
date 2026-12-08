import unittest

from factory.resources import fmt_mem, parse_mem, pick_launchable

GiB = 1024**3
STD, HEAVY = parse_mem("2560m"), parse_mem("4g")


def pick(ready, running=(), budget=int(6.65 * GiB), slots=5):
    # tasks are (name, limit) pairs
    return pick_launchable(list(ready), list(running), lambda t: t[1], budget, slots)


class TestParseMem(unittest.TestCase):
    def test_docker_units_are_binary(self):
        self.assertEqual(parse_mem("2560m"), 2560 * 1024**2)
        self.assertEqual(parse_mem("4g"), 4 * GiB)
        self.assertEqual(parse_mem("4gb"), 4 * GiB)
        self.assertEqual(parse_mem("512k"), 512 * 1024)
        self.assertEqual(parse_mem("1024"), 1024)
        self.assertEqual(parse_mem(7), 7)

    def test_rejects_garbage(self):
        with self.assertRaises(ValueError):
            parse_mem("lots")

    def test_format(self):
        self.assertEqual(fmt_mem(STD), "2.5 GiB")
        self.assertEqual(fmt_mem(412 * 1024**2), "412 MiB")
        self.assertEqual(fmt_mem(None), "—")
        self.assertEqual(fmt_mem(90 * 1024), "90 KiB")


class TestPickLaunchable(unittest.TestCase):
    def test_two_heavy_do_not_fit_a_6_65_gib_budget(self):
        launch, too_big, waiting = pick([("v1", HEAVY), ("v2", HEAVY)])
        self.assertEqual([t[0] for t in launch], ["v1"])
        self.assertEqual(waiting[0], "memory")
        self.assertEqual(waiting[1][0], "v2")

    def test_heavy_plus_standard_fits(self):
        launch, _, waiting = pick([("v1", HEAVY), ("b1", STD)])
        self.assertEqual([t[0] for t in launch], ["v1", "b1"])
        self.assertIsNone(waiting)

    def test_running_tasks_count_against_the_budget(self):
        launch, _, waiting = pick([("b1", STD)], running=[("v1", HEAVY), ("b0", STD)])
        self.assertEqual(launch, [])
        self.assertEqual(waiting[0], "memory")

    def test_strict_fifo_small_tasks_do_not_jump_a_waiting_big_one(self):
        launch, _, waiting = pick([("v2", HEAVY), ("b1", STD)], running=[("v1", HEAVY)])
        self.assertEqual(launch, [])  # b1 would fit, but v2 is first in line
        self.assertEqual(waiting[1][0], "v2")

    def test_slot_limit_still_applies(self):
        launch, _, waiting = pick([("b1", STD), ("b2", STD)], slots=1)
        self.assertEqual([t[0] for t in launch], ["b1"])
        self.assertEqual(waiting, ("slots",))

    def test_task_bigger_than_the_budget_is_taken_out_not_blocking(self):
        launch, too_big, waiting = pick([("huge", 10 * GiB), ("b1", STD)])
        self.assertEqual([t[0] for t in too_big], ["huge"])
        self.assertEqual([t[0] for t in launch], ["b1"])


if __name__ == "__main__":
    unittest.main()
