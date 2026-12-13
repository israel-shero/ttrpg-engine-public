import unittest

from ttrpg_engine.integrations.common.transport import (
    BoundedReader,
    CredentialRef,
    Failure,
    ReadLimits,
    Response,
    TransportError,
)

ORIGIN = "https://provider.example"
URL = ORIGIN + "/export"


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeDriver:
    def __init__(self, clock: Clock, *outcomes: Response | Exception) -> None:
        self.clock = clock
        self.outcomes = iter(outcomes)
        self.calls: list[tuple[str, CredentialRef | None, float, int]] = []

    def get(
        self, url: str, *, credential: CredentialRef | None, timeout: float, max_bytes: int
    ) -> Response:
        self.calls.append((url, credential, timeout, max_bytes))
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class TransportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.credential = CredentialRef("opaque-config-key")

    def reader(self, driver: FakeDriver, limits: ReadLimits = ReadLimits()) -> BoundedReader:
        return BoundedReader(driver, origin=ORIGIN, limits=limits, credential=self.credential,
                             monotonic=self.clock.monotonic, sleep=self.clock.sleep)

    def test_retries_timeout_with_bounded_attempts_and_redacts_errors(self) -> None:
        driver = FakeDriver(self.clock, TimeoutError("hidden"), TimeoutError("hidden"))
        reader = self.reader(driver, ReadLimits(timeout=4, max_attempts=2, max_bytes=8))
        with self.assertRaises(TransportError) as caught:
            reader.get(URL)
        self.assertEqual(caught.exception.failure, Failure.TIMEOUT)
        self.assertEqual(str(caught.exception), "timeout")
        self.assertEqual(driver.calls, [(URL, self.credential, 4, 8), (URL, self.credential, 3, 8)])
        self.assertNotIn("opaque-config-key", repr(self.credential))

    def test_retry_after_and_spacing_apply_across_calls(self) -> None:
        driver = FakeDriver(self.clock, Response(429, b"", 2), Response(503, b""),
                            Response(200, b"ok"), Response(200, b"next"))
        reader = self.reader(driver)
        self.assertEqual(reader.get(URL), b"ok")
        self.assertEqual(reader.get(URL), b"next")
        self.assertEqual([call[2] for call in driver.calls], [10, 8, 7, 9])
        self.assertEqual(self.clock.now, 4)

    def test_retry_after_beyond_deadline_survives_to_next_call(self) -> None:
        driver = FakeDriver(self.clock, Response(429, b"", 30), Response(200, b"ok"))
        reader = self.reader(driver)
        with self.assertRaises(TransportError) as caught:
            reader.get(URL)
        self.assertEqual(caught.exception.failure, Failure.RATE_LIMIT)
        with self.assertRaises(TransportError) as caught:
            reader.get(URL)
        self.assertEqual(caught.exception.failure, Failure.TIMEOUT)
        self.assertEqual(len(driver.calls), 1)
        self.clock.now = 30
        self.assertEqual(reader.get(URL), b"ok")

    def test_destination_is_checked_before_driver_and_redirect_is_never_retried(self) -> None:
        driver = FakeDriver(self.clock, Response(302, b"external redirect"))
        reader = self.reader(driver)
        for bad_url in ("http://provider.example/export", "https://other.example/",
                        ORIGIN + ":444/export", ORIGIN + "?credential=hidden",
                        "https://user@provider.example/", ORIGIN + "\\@other.example/"):
            with self.subTest(bad_url=bad_url), self.assertRaises(TransportError) as caught:
                reader.get(bad_url)
            self.assertEqual(caught.exception.failure, Failure.DESTINATION)
        self.assertFalse(driver.calls)
        with self.assertRaises(TransportError) as caught:
            reader.get(URL)
        self.assertEqual(caught.exception.failure, Failure.REMOTE_ERROR)
        self.assertEqual(len(driver.calls), 1)

    def test_oversize_and_io_errors_fail_without_retry(self) -> None:
        for outcome, failure in ((Response(200, b"12345"), Failure.TOO_LARGE),
                                 (OSError("hidden"), Failure.REMOTE_ERROR)):
            driver = FakeDriver(self.clock, outcome)
            with self.subTest(failure=failure), self.assertRaises(TransportError) as caught:
                self.reader(driver, ReadLimits(max_bytes=4)).get(URL)
            self.assertEqual(caught.exception.failure, failure)
            self.assertEqual(len(driver.calls), 1)
