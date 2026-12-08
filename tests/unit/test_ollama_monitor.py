"""The Ollama status reader behind polling: no network, a scripted reading function."""
import threading
import time
import unittest

from ollama_monitor import OllamaMonitor


def until(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return False


class OllamaMonitorTests(unittest.TestCase):
    def monitor(self, read, **options):
        monitor = OllamaMonitor(read, **options)
        self.addCleanup(monitor.stop)
        return monitor

    def test_only_the_first_reading_waits_and_later_ones_arrive_in_the_background(self):
        release, readings = threading.Event(), []

        def read():
            readings.append(len(readings))
            if len(readings) > 1:
                release.wait(10)
            return {'reading': readings[-1]}

        self.addCleanup(release.set)
        monitor = self.monitor(read, interval=0.01)
        self.assertEqual(monitor.latest(), {'reading': 0})
        self.assertTrue(until(lambda: len(readings) > 1))
        started = time.perf_counter()
        for _ in range(20):
            self.assertEqual(monitor.latest(), {'reading': 0})
        self.assertLess(time.perf_counter() - started, 2)
        release.set()
        self.assertTrue(until(lambda: monitor.latest()['reading'] > 0))

    def test_reading_stops_when_nobody_asks_and_resumes_with_the_next_reader(self):
        readings = []

        def read():
            readings.append(len(readings))
            return readings[-1]

        monitor = self.monitor(read, interval=0.01, idle=0.05)
        self.assertEqual(monitor.latest(), 0)
        self.assertTrue(until(lambda: monitor.thread is None))
        count = len(readings)
        time.sleep(0.1)
        self.assertEqual(len(readings), count)
        # The old reading is returned at once and replaced shortly after.
        self.assertEqual(monitor.latest(), count - 1)
        self.assertTrue(until(lambda: len(readings) > count))

    def test_a_stopped_monitor_keeps_its_last_reading_and_reads_no_more(self):
        readings = []

        def read():
            readings.append(len(readings))
            return readings[-1]

        monitor = self.monitor(read, interval=0.01)
        monitor.latest()
        self.assertTrue(until(lambda: len(readings) > 2))
        monitor.stop()
        self.assertTrue(until(lambda: monitor.thread is None))
        count = len(readings)
        time.sleep(0.05)
        self.assertEqual(monitor.latest(), count - 1)
        self.assertEqual(len(readings), count)


if __name__ == '__main__':
    unittest.main(verbosity=2)
