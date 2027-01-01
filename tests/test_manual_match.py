import os
from unittest.mock import patch, MagicMock

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from backend.core import tmdb as tmdb_mod
from backend.core.watcher import log_watcher_event

client = TestClient(app)


def movie(id, title, year, lang="te", **extra):
    return {"id": id, "title": title, "original_title": title, "release_date": f"{year}-05-01",
            "original_language": lang, "overview": "", "poster_path": None, **extra}


@patch("backend.core.tmdb.tmdb.Search")
def test_candidates_rank_title_year_and_language(mock_search):
    results = [movie(1, "Varsham", 2014, "ml"), movie(2, "Varsham", 2004, "te"), movie(3, "Something Else", 2004)]
    mock_search.return_value.movie.return_value = {"results": results}
    found = tmdb_mod.search_candidates("Varsham_2004_Telugu_HDRip_1080p.mkv")
    assert [c["tmdb_id"] for c in found][:2] == [2, 1]
    assert found[0]["year"] == "2004"
    assert len({c["tmdb_id"] for c in found}) == len(found)  # each film once


@patch("backend.core.tmdb.tmdb.Search")
def test_candidates_keep_low_scores(mock_search):
    # Below the auto-match threshold, but still offered as a choice
    mock_search.return_value.movie.return_value = {"results": [movie(7, "Mayan: Beyond the Shadows", 2026)]}
    found = tmdb_mod.search_candidates("Mayan.Chapter.1.Beyond.the.Shadows.2026.1080p.mkv")
    assert found and found[0]["tmdb_id"] == 7


@patch("backend.core.tmdb.tmdb.Search")
def test_candidates_manual_query(mock_search):
    mock_search.return_value.movie.return_value = {"results": [movie(9, "Mayan", 2026)]}
    tmdb_mod.search_candidates("whatever.mkv", query="Mayan", year=2026)
    calls = mock_search.return_value.movie.call_args_list
    assert calls[0].kwargs == {"query": "Mayan", "year": 2026}


@pytest.fixture
def watch_dir(tmp_path, monkeypatch):
    from backend.core.watcher import watcher_manager
    monkeypatch.setattr(watcher_manager, "watched_path", str(tmp_path))
    return tmp_path


def test_watch_folder_shows_latest_state_once(watch_dir):
    f = watch_dir / "Mayan.2026.mkv"
    f.write_bytes(b"x")
    log_watcher_event("scan", str(f), "detected")
    log_watcher_event("scan", str(f), "skipped", "Low TMDB confidence")
    gone = str(watch_dir / "Gone.2026.mkv")
    log_watcher_event("scan", gone, "skipped", "Low TMDB confidence")
    items = [i for i in client.get("/api/watch-folder").json() if i["file_path"].startswith(str(watch_dir))]
    assert len(items) == 1
    assert items[0]["needs_match"] is True and items[0]["action"] == "skipped"


def test_candidates_reject_files_outside_watch_folder(watch_dir, tmp_path_factory):
    outside = tmp_path_factory.mktemp("other") / "Film.2026.mkv"
    outside.write_bytes(b"x")
    assert client.get("/api/match/candidates", params={"file_path": str(outside)}).status_code == 400
    assert client.get("/api/match/candidates", params={"file_path": str(watch_dir / "../etc/passwd")}).status_code == 400


def test_apply_files_the_movie_and_clears_it(watch_dir):
    f = watch_dir / "Varsham.2004.mkv"
    f.write_bytes(b"x")
    log_watcher_event("scan", str(f), "skipped", "Low TMDB confidence")
    with patch("backend.core.processor.process_with_match",
               return_value={"status": "processed", "reason": "Moved to Varsham (2004)"}) as pm:
        r = client.post("/api/match/apply", json={"file_path": str(f), "tmdb_id": 2})
    assert r.status_code == 200, r.text
    pm.assert_called_once_with(os.path.realpath(f), 2)
    # Still on disk here because the move was mocked, but its latest state is now processed
    assert not [i for i in client.get("/api/watch-folder").json() if i["file_path"] == str(f)]


def test_apply_reports_refusal(watch_dir):
    f = watch_dir / "Tiny.2004.mkv"
    f.write_bytes(b"x")
    r = client.post("/api/match/apply", json={"file_path": str(f), "tmdb_id": 2})
    assert r.status_code == 400
    assert "small" in r.json()["message"]


def test_process_with_match_uses_picked_film(tmp_path):
    from backend.core import processor
    f = tmp_path / "Mayan.Chapter.1.2026.mkv"
    f.write_bytes(b"x")
    meta = {"title": "Mayan", "year": "2026", "tmdb_id": 5, "original_language": "te"}
    with patch.object(processor, "MIN_MOVIE_SIZE_BYTES", 0), \
         patch.object(processor, "get_movie_by_id", return_value=meta), \
         patch.object(processor, "file_movie", return_value={"status": "processed"}) as fm:
        assert processor.process_with_match(str(f), 5)["status"] == "processed"
    fm.assert_called_once_with(str(f), meta)
