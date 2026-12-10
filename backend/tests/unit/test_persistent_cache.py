"""The MarketAux cache has to survive a redeploy.

Everything here is about crossing a process boundary. A cache that only ever
lives in one process cannot get expiry wrong in an interesting way; one that is
read back by a different process can, and the MarketAux free tier charges 1% of
a day's budget for every mistake.
"""

from __future__ import annotations

import json
import time

import pytest

from app.utils.ttl_cache import PersistentTTLCache, TTLCache


def _cache(tmp_path, ttl=3600.0, name="marketaux.json"):
    return PersistentTTLCache(ttl, str(tmp_path / name))


class TestSurvivingTheProcess:
    def test_a_second_process_reads_what_the_first_wrote(self, tmp_path):
        # The whole point: two separate instances over one file stand in for
        # the container before and after a redeploy.
        _cache(tmp_path).set("AAPL:10:0", [{"title": "a"}])
        assert _cache(tmp_path).get("AAPL:10:0") == [{"title": "a"}]

    def test_expiry_is_wall_clock_so_it_means_something_next_process(self, tmp_path):
        # A monotonic deadline is relative to a zero the process picks, so one
        # written by another process is nonsense. The stored deadline must be
        # comparable to time.time().
        _cache(tmp_path, ttl=3600.0).set("K", "v")
        stored = json.loads((tmp_path / "marketaux.json").read_text())
        expires_at, _ = stored["K"]
        assert time.time() + 3500 < expires_at < time.time() + 3700

    def test_an_entry_that_expired_while_the_process_was_down_is_not_served(
        self, tmp_path
    ):
        # The redeploy case that matters most: a long deploy gap must not
        # resurrect stale sentiment just because the file still holds it.
        (tmp_path / "marketaux.json").write_text(
            json.dumps({"K": [time.time() - 1, "stale"]})
        )
        assert _cache(tmp_path).get("K") is None

    def test_an_entry_still_inside_its_ttl_is_served(self, tmp_path):
        (tmp_path / "marketaux.json").write_text(
            json.dumps({"K": [time.time() + 600, "fresh"]})
        )
        assert _cache(tmp_path).get("K") == "fresh"

    def test_expired_entries_are_dropped_from_the_file_not_just_hidden(self, tmp_path):
        # Otherwise the file grows by every ticker ever asked for, forever.
        path = tmp_path / "marketaux.json"
        path.write_text(
            json.dumps({"old": [time.time() - 1, "x"], "live": [time.time() + 600, "y"]})
        )
        cache = _cache(tmp_path)
        cache.set("new", "z")
        assert set(json.loads(path.read_text())) == {"live", "new"}


class TestDegradingInsteadOfFailing:
    """A cache is an optimisation. Nothing here may cost a request handler."""

    def test_no_path_behaves_like_the_plain_cache(self, tmp_path):
        cache = PersistentTTLCache(3600.0)
        cache.set("K", "v")
        assert cache.get("K") == "v"
        assert not list(tmp_path.iterdir())

    def test_a_corrupt_file_reads_as_a_cold_start(self, tmp_path):
        (tmp_path / "marketaux.json").write_text("{not json")
        cache = _cache(tmp_path)
        assert cache.get("K") is None
        cache.set("K", "v")
        assert cache.get("K") == "v"

    def test_a_file_of_the_wrong_shape_reads_as_a_cold_start(self, tmp_path):
        (tmp_path / "marketaux.json").write_text(json.dumps(["not", "a", "dict"]))
        assert _cache(tmp_path).get("K") is None

    @pytest.mark.parametrize(
        "entry",
        [
            "not-a-pair",
            [1],
            [1, 2, 3],
            ["not-a-number", "v"],
            None,
        ],
        ids=["string", "too-short", "too-long", "bad-deadline", "null"],
    )
    def test_a_malformed_entry_is_skipped_not_fatal(self, tmp_path, entry):
        (tmp_path / "marketaux.json").write_text(
            json.dumps({"bad": entry, "good": [time.time() + 600, "v"]})
        )
        cache = _cache(tmp_path)
        assert cache.get("bad") is None
        assert cache.get("good") == "v"

    def test_an_unwritable_path_still_caches_in_memory(self, tmp_path):
        # A read-only mount must cost persistence, not correctness.
        unwritable = tmp_path / "ro"
        unwritable.mkdir()
        unwritable.chmod(0o500)
        try:
            cache = PersistentTTLCache(3600.0, str(unwritable / "c.json"))
            cache.set("K", "v")
            assert cache.get("K") == "v"
        finally:
            unwritable.chmod(0o700)

    def test_a_value_that_will_not_serialise_stays_in_memory(self, tmp_path):
        # Dropping it from the live cache to match the file would turn a disk
        # problem into a quota problem.
        cache = _cache(tmp_path)
        cache.set("K", {object()})
        assert cache.get("K") is not None

    def test_a_missing_directory_is_created(self, tmp_path):
        cache = PersistentTTLCache(3600.0, str(tmp_path / "deep" / "nested" / "c.json"))
        cache.set("K", "v")
        assert _cache(tmp_path / "deep" / "nested", name="c.json").get("K") == "v"

    def test_no_temporary_file_is_left_behind(self, tmp_path):
        _cache(tmp_path).set("K", "v")
        assert [p.name for p in tmp_path.iterdir()] == ["marketaux.json"]


class TestItIsStillATTLCache:
    def test_clearing_empties_the_file_too(self, tmp_path):
        cache = _cache(tmp_path)
        cache.set("K", "v")
        cache.clear()
        assert cache.get("K") is None
        assert json.loads((tmp_path / "marketaux.json").read_text()) == {}

    def test_a_zero_ttl_caches_nothing(self, tmp_path):
        cache = _cache(tmp_path, ttl=0.0)
        cache.set("K", "v")
        assert cache.get("K") is None

    def test_the_plain_cache_is_untouched_by_all_this(self):
        # The in-memory cache is still the right default everywhere else, and
        # it must not have grown a filesystem dependency.
        cache = TTLCache(3600.0)
        cache.set("K", "v")
        assert cache.get("K") == "v"
        assert not hasattr(cache, "_path")


class TestTheMarketauxWiring:
    def test_marketaux_uses_the_persistent_cache(self):
        from app.services.ingestion.sentiment import sentiment_data_fetcher as fetcher

        assert isinstance(fetcher._marketaux_cache, PersistentTTLCache)

    def test_it_is_memory_only_unless_the_path_is_configured(self, monkeypatch):
        # The default for local runs, tests and any deploy with no volume: the
        # behaviour must be identical to before this existed.
        monkeypatch.delenv("MARKETAUX_CACHE_PATH", raising=False)
        from app.services.ingestion.sentiment import sentiment_data_fetcher as fetcher

        assert fetcher.MARKETAUX_CACHE_PATH == ""
        assert fetcher._marketaux_cache._path is None

    def test_the_keyless_sources_are_not_persisted(self):
        # Reddit and Yahoo have no daily ceiling, so a restart costs them one
        # request. Writing those to disk would buy nothing.
        from app.services.ingestion.sentiment import sentiment_data_fetcher as fetcher

        assert not isinstance(fetcher._reddit_cache, PersistentTTLCache)
        assert not isinstance(fetcher._yahoo_cache, PersistentTTLCache)
