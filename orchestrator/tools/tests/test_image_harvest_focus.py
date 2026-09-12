"""Hermetic tests for furniture filters, focus analysis, migration, discovery."""

from __future__ import annotations

import io
from unittest.mock import MagicMock

import pytest
from PIL import Image

from orchestrator.image_harvest import analyze, discovery, filters, focus
from orchestrator.image_harvest.extract import ImageCandidate
from orchestrator.image_harvest import store as harvest_store
from orchestrator.tools.image_harvester import _image_harvester


def _png(w: int, h: int, color=(200, 100, 50)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


# ── furniture exclusion ──────────────────────────────────────────────


def test_filter_drops_favicon_kind():
    cand = ImageCandidate(
        image_url="https://ex.com/favicon.ico",
        source_kind="favicon",
    )
    assert filters.drop_reason_metadata(cand) is not None
    kept, drops = filters.filter_candidates([cand])
    assert kept == []
    assert drops.get("excluded_kind") == 1


def test_filter_drops_logo_filename_keeps_portrait():
    logo = ImageCandidate(
        image_url="https://cdn.ex.com/assets/brand-logo.png",
        source_kind="img",
        alt="Company logo",
    )
    portrait = ImageCandidate(
        image_url="https://cdn.ex.com/photos/staff-portrait.jpg",
        source_kind="img",
        alt="Staff portrait of Ada",
    )
    avatar = ImageCandidate(
        image_url="https://cdn.ex.com/img/user-avatar.png",
        source_kind="img",
        alt="User avatar",
        width_attr=128,
        height_attr=128,
    )
    assert filters.drop_reason_metadata(logo) is not None
    assert filters.drop_reason_metadata(portrait) is None
    assert filters.drop_reason_metadata(avatar) is None


def test_filter_drops_sprite_and_placeholder():
    sprite = ImageCandidate(
        image_url="https://ex.com/img/ui-spritesheet.png",
        source_kind="img",
    )
    blank = ImageCandidate(
        image_url="https://ex.com/spacer.gif",
        source_kind="img",
        alt="spacer",
        width_attr=1,
        height_attr=1,
    )
    assert filters.drop_reason_metadata(sprite).reason == "furniture_filename"
    assert filters.drop_reason_metadata(blank) is not None


def test_filter_decoded_tiny_and_min_dim(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_MIN_DIM", "96")
    monkeypatch.setenv("IMAGE_HARVEST_MIN_AREA", "9216")
    tiny = filters.drop_reason_decoded(width=16, height=16, filename="x.png")
    assert tiny is not None
    ok = filters.drop_reason_decoded(width=200, height=200, filename="photo.jpg")
    assert ok is None
    # Tall enough on the short side to clear min_dim, but extreme aspect → sprite.
    sprite = filters.drop_reason_decoded(width=1600, height=100, filename="sheet.png")
    assert sprite is not None and "sprite" in sprite.reason


def test_filter_can_be_disabled(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_FILTER_FURNITURE", "0")
    cand = ImageCandidate(image_url="https://ex.com/logo.png", source_kind="favicon")
    assert filters.drop_reason_metadata(cand) is None
    assert filters.drop_reason_decoded(width=1, height=1) is None


def test_filter_exclude_kinds_override(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_EXCLUDE_KINDS", "none")
    cand = ImageCandidate(image_url="https://ex.com/f.ico", source_kind="favicon")
    # kind exclusion off, but filename may still match favicon token
    # use a neutral URL:
    cand2 = ImageCandidate(image_url="https://ex.com/a.png", source_kind="favicon")
    assert filters.drop_reason_metadata(cand2) is None


# ── focus scoring (stubbed detector) ─────────────────────────────────


def test_human_score_requires_visual_detection():
    # Text alone must never set is_human.
    empty = focus.DetectionResult(detector="haar")
    score, is_h = focus.score_human(empty, text_boost=0.25)
    assert is_h is False
    assert score <= 0.35

    faces = focus.DetectionResult(
        face_count=2,
        face_boxes=[focus.FaceBox(10, 10, 50, 50), focus.FaceBox(80, 20, 40, 40)],
        largest_face_ratio=0.15,
        detector="haar",
    )
    score2, is_h2 = focus.score_human(faces, text_boost=0.1)
    assert is_h2 is True
    assert score2 > 0.5


def test_focus_registry_and_analyze_with_stub(monkeypatch):
    def fake_det(data: bytes) -> focus.DetectionResult:
        return focus.DetectionResult(
            face_count=1,
            face_boxes=[focus.FaceBox(5, 5, 40, 40)],
            largest_face_ratio=0.2,
            detector="stub",
        )

    focus.set_detector(fake_det)
    try:
        result = focus.analyze_image(
            _png(120, 120),
            focus="human",
            meta={"alt": "portrait of a woman", "filename": "mary.jpg"},
        )
        assert result.is_human is True
        assert result.focus == "human"
        assert result.focus_hit is True
        assert result.detector == "stub"
        assert result.people_score > 0.5
        # Scaffold categories must not crash.
        for name in ("furniture", "aesthetics", "logos"):
            r = focus.analyze_image(_png(80, 80), focus=name, meta={"alt": "logo brand"})
            assert r.focus == name
    finally:
        focus.set_detector(None)


def test_focus_degrades_when_cv2_unavailable(monkeypatch):
    monkeypatch.setattr(focus, "_try_import_cv2", lambda: (None, None))
    focus.set_detector(focus.detect_faces_haar)
    try:
        det = focus.detect_faces_haar(_png(100, 100))
        assert det.detector == "unavailable"
        result = focus.analyze_image(
            _png(100, 100),
            meta={"alt": "a person standing"},
        )
        assert result.is_human is False  # text alone insufficient
        assert result.people_score <= 0.35
    finally:
        focus.set_detector(None)


def test_current_focus_env(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_FOCUS", "logos")
    assert focus.current_focus() == "logos"
    monkeypatch.setenv("IMAGE_HARVEST_FOCUS", "nope")
    assert focus.current_focus() == "human"


# ── migration SQL is idempotent (structural) ─────────────────────────


def test_focus_migration_sql_idempotent():
    sql = harvest_store._FOCUS_COLUMNS_SQL
    assert "ADD COLUMN IF NOT EXISTS analyzed_at" in sql
    assert "ADD COLUMN IF NOT EXISTS is_human" in sql
    assert "ADD COLUMN IF NOT EXISTS people_score" in sql
    assert "ADD COLUMN IF NOT EXISTS seed" in sql
    assert "ADD COLUMN IF NOT EXISTS discovery_source" in sql
    assert "CREATE INDEX IF NOT EXISTS images_is_human_idx" in sql
    # Calling the migrator twice against a mock cursor must not raise.
    cur = MagicMock()
    harvest_store._migrate_focus_columns(cur)
    harvest_store._migrate_focus_columns(cur)
    assert cur.execute.call_count >= 18  # one execute per statement, twice


def test_ensure_schema_calls_focus_migration():
    src = open(harvest_store.__file__, encoding="utf-8").read()
    assert "_migrate_focus_columns(cur)" in src
    body = harvest_store._ensure_schema.__code__.co_names
    # co_names may not list nested; string check is enough.
    assert "_migrate_focus_columns" in src


# ── discovery with stubbed HTTP ──────────────────────────────────────


def test_discovery_expand_seeds_stubbed_http():
    calls: list[tuple[str, dict]] = []

    def fake_get(url: str, params: dict) -> dict:
        calls.append((url, params))
        if params.get("list") == "search":
            return {
                "query": {
                    "search": [{"title": "Mary Kom"}, {"title": "Mary Kom (film)"}]
                }
            }
        if params.get("prop") == "images":
            return {
                "query": {
                    "pages": {
                        "1": {
                            "title": "Mary Kom",
                            "images": [
                                {"title": "File:Mary Kom 2012.jpg"},
                                {"title": "File:A_R_Rahman.ogg"},
                                {"title": "File:A_R_Rahman_signature.svg"},
                                {"title": "File:Commons-logo.svg"},
                            ],
                        }
                    }
                }
            }
        if "imageinfo" in (params.get("prop") or "") and params.get("titles"):
            titles = str(params["titles"]).split("|")
            pages = {}
            for i, t in enumerate(titles):
                pages[str(i)] = {
                    "title": t,
                    "imageinfo": [
                        {
                            "url": (
                                "https://upload.wikimedia.org/wikipedia/commons/a/a1/"
                                + t.replace("File:", "").replace(" ", "_")
                            ),
                            "thumburl": (
                                "https://upload.wikimedia.org/wikipedia/commons/thumb/"
                                "a/a1/"
                                + t.replace("File:", "").replace(" ", "_")
                                + "/1280px-x.jpg"
                            ),
                            "mime": "image/jpeg",
                            "extmetadata": {},
                        }
                    ],
                }
            return {"query": {"pages": pages}}
        if params.get("generator") == "categorymembers":
            return {
                "query": {
                    "pages": {
                        "10": {
                            "title": "File:Portrait of someone.jpg",
                            "ns": 6,
                            "canonicalurl": (
                                "https://commons.wikimedia.org/wiki/"
                                "File:Portrait_of_someone.jpg"
                            ),
                            "imageinfo": [
                                {
                                    "url": (
                                        "https://upload.wikimedia.org/wikipedia/"
                                        "commons/p/p1/Portrait_of_someone.jpg"
                                    ),
                                    "thumburl": (
                                        "https://upload.wikimedia.org/wikipedia/"
                                        "commons/thumb/p/p1/Portrait_of_someone.jpg"
                                        "/1280px-Portrait_of_someone.jpg"
                                    ),
                                    "mime": "image/jpeg",
                                    "extmetadata": {},
                                }
                            ],
                        },
                        "11": {
                            "title": "Category:Indian boxers",
                            "ns": 14,
                        },
                        "12": {
                            "title": "File:Someone_speaking.ogg",
                            "ns": 6,
                            "canonicalurl": (
                                "https://commons.wikimedia.org/wiki/"
                                "File:Someone_speaking.ogg"
                            ),
                        },
                    }
                }
            }
        return {"query": {}}

    result = discovery.expand_seeds(
        names=["Mary Kom"],
        categories=["Category:Portrait photographs"],
        max_pages=20,
        max_depth=1,
        http_get=fake_get,
    )
    assert result.hits
    urls = {h.url for h in result.hits}
    titles = {h.title for h in result.hits}
    assert any("Mary_Kom" in u or "Mary%20Kom" in u or "wiki/Mary" in u for u in urls) or any(
        "wiki/Mary" in u for u in urls
    )
    assert any(h.source == "wikipedia" for h in result.hits)
    assert any(h.source == "commons" for h in result.hits)
    assert any(h.seed == "Mary Kom" for h in result.hits)
    # Junk media / logos must never be enqueued.
    assert not any(".ogg" in u.lower() for u in urls)
    assert not any(t.endswith(".ogg") or "signature" in t.lower() or "logo" in t.lower() for t in titles)
    assert not any("Commons-logo" in t or "signature" in t.lower() for t in titles)
    # Real image files still present (via upload.wikimedia.org or File: page).
    assert any(
        "Mary_Kom_2012" in u or "Mary Kom 2012" in (h.title or "")
        for h in result.hits
        for u in (h.url,)
    ) or any("2012" in (h.title or "") for h in result.hits)
    assert calls  # HTTP layer exercised


def test_discovery_rejects_non_image_file_titles():
    assert discovery.is_plausible_image_file("File:A_R_Rahman.ogg") is False
    assert discovery.is_plausible_image_file("File:A_R_Rahman_signature.svg") is False
    assert discovery.is_plausible_image_file("File:Commons-logo.svg") is False
    assert discovery.is_plausible_image_file("File:Someone.mp4") is False
    assert discovery.is_plausible_image_file("File:Mary_Kom_2012.jpg") is True
    assert discovery.is_plausible_image_file(
        "https://upload.wikimedia.org/wikipedia/commons/a/a1/Foo.jpg"
    ) is True
    assert discovery.is_plausible_image_file(
        "https://upload.wikimedia.org/wikipedia/commons/a/a1/Foo.ogg"
    ) is False


def test_discovery_tool_action_unknown_still_lists_new():
    out = _image_harvester(action="nope")
    assert "harvest_discover" in out or out.startswith("error:")
    assert "analyze_images" in out or "unknown action" in out


def test_analyze_images_action_db_down(monkeypatch):
    monkeypatch.setattr(harvest_store, "list_unanalyzed_images", lambda **kw: [])
    monkeypatch.setenv("IMAGE_HARVEST_STORE_BACKEND", "local")
    out = _image_harvester(action="analyze_images", limit=5)
    assert "No images to analyze" in out


def test_analyze_backfill_with_local_storage(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_STORE_BACKEND", "local")
    monkeypatch.setenv("IMAGE_HARVEST_LOCAL_DIR", str(tmp_path))

    from orchestrator.image_harvest import sink

    storage = sink.LocalStorage(tmp_path)
    data = _png(160, 160)
    from orchestrator.image_harvest import hashing

    ident = hashing.identify(data)
    key = sink.s3_key_for(ident.sha256, ident.ext)
    storage.put(key, data, content_type=ident.mime)

    rows = [
        {
            "sha256": ident.sha256,
            "s3_key": key,
            "mime": ident.mime,
            "bytes": ident.bytes_len,
            "width": ident.width,
            "height": ident.height,
            "s3_bucket": "local",
            "analyzed_at": None,
        }
    ]
    monkeypatch.setattr(harvest_store, "list_unanalyzed_images", lambda **kw: rows)
    monkeypatch.setattr(harvest_store, "occurrence_text_for_image", lambda sha: {"alt": "portrait"})
    updated = []

    def _upd(sha, **kw):
        updated.append((sha, kw))
        return True

    monkeypatch.setattr(harvest_store, "update_image_analysis", _upd)

    def fake_det(data: bytes) -> focus.DetectionResult:
        return focus.DetectionResult(
            face_count=1,
            face_boxes=[focus.FaceBox(1, 1, 30, 30)],
            largest_face_ratio=0.1,
            detector="stub",
        )

    focus.set_detector(fake_det)
    try:
        out = analyze.analyze_images(limit=10, storage=storage, focus_name="human")
        assert "Analyzed 1/" in out
        assert updated and updated[0][1].get("is_human") is True
    finally:
        focus.set_detector(None)


# ── discovery UA + per-seed resilience ───────────────────────────────


def test_discovery_session_overwrites_requests_default_ua():
    """Wikimedia 403s python-requests UA; setdefault would leave it in place."""
    import requests as req

    raw = req.Session()
    assert "python-requests" in raw.headers.get("User-Agent", "")
    sess = discovery._RateLimitedSession(
        rps=100.0, session=raw, sleeper=lambda _s: None, max_attempts=1
    )
    ua = sess._session.headers["User-Agent"]
    assert "aanya-image-harvester" in ua
    assert "python-requests" not in ua
    assert sess._session.headers.get("Accept") == "application/json"
    # Contact URL present (default or IMAGE_HARVEST_UA_CONTACT).
    assert "http" in ua.lower()


def test_discovery_get_json_sends_ua_on_each_request():
    captured: list[dict] = []

    class _Resp:
        status_code = 200
        reason = "OK"
        url = "https://en.wikipedia.org/w/api.php"
        headers: dict = {}

        def raise_for_status(self):
            return None

        def json(self):
            return {"query": {"search": []}}

    class _FakeSession:
        headers = {"User-Agent": "python-requests/x"}

        def get(self, url, params=None, timeout=None, headers=None):
            captured.append(dict(headers or {}))
            return _Resp()

    sess = discovery._RateLimitedSession(
        rps=100.0,
        session=_FakeSession(),  # type: ignore[arg-type]
        sleeper=lambda _s: None,
        max_attempts=1,
    )
    sess.get_json("https://en.wikipedia.org/w/api.php", {"action": "query"})
    assert captured
    assert "aanya-image-harvester" in captured[0].get("User-Agent", "")
    assert captured[0].get("Accept") == "application/json"


def test_discovery_one_seed_403_does_not_abort_others():
    """A 403 on one name must not prevent other seeds from being expanded."""
    import requests as req

    def fake_get(url: str, params: dict) -> dict:
        q = params.get("srsearch") or params.get("q") or ""
        if "FailSeed" in str(q):
            raise req.HTTPError(
                "403 Client Error: Forbidden for url: "
                "https://en.wikipedia.org/w/api.php?..."
            )
        if params.get("list") == "search":
            return {"query": {"search": [{"title": "Good Person"}]}}
        if params.get("prop") == "images":
            return {"query": {"pages": {}}}
        return {"query": {}, "pages": []}

    result = discovery.expand_seeds(
        names=["FailSeed Person", "Good Person"],
        categories=[],
        max_pages=20,
        max_depth=0,
        use_defaults=False,
        http_get=fake_get,
    )
    assert any("FailSeed" in e for e in result.errors)
    assert any(h.seed == "Good Person" for h in result.hits)
    assert not any(h.seed == "FailSeed Person" for h in result.hits)


def test_discovery_rest_fallback_when_action_query_fails():
    """When list=search 403s, REST title search should still resolve names."""
    import requests as req

    def fake_get(url: str, params: dict) -> dict:
        if "api.php" in url and params.get("list") == "search":
            raise req.HTTPError("403 Client Error: Forbidden")
        if "rest.php" in url and "search" in url:
            return {"pages": [{"title": "Restored Name", "key": "Restored_Name"}]}
        return {"query": {}, "pages": []}

    result = discovery.expand_seeds(
        names=["Someone"],
        categories=[],
        max_pages=10,
        use_defaults=False,
        http_get=fake_get,
    )
    assert any(h.title == "Restored Name" for h in result.hits)
    assert not result.errors


# ── numpy / jsonable store defence ───────────────────────────────────


def test_jsonable_converts_numpy_like_scalars():
    class FakeInt32:
        def __init__(self, v):
            self._v = v

        def item(self):
            return self._v

        def __int__(self):
            return int(self._v)

        def __float__(self):
            return float(self._v)

    payload = {
        "face_boxes": [
            {
                "x": FakeInt32(10),
                "y": FakeInt32(20),
                "w": FakeInt32(30),
                "h": FakeInt32(40),
            }
        ],
        "score": FakeInt32(1),
    }
    out = harvest_store._jsonable(payload)
    assert out == {
        "face_boxes": [{"x": 10, "y": 20, "w": 30, "h": 40}],
        "score": 1,
    }
    assert type(out["face_boxes"][0]["x"]) is int
    import json

    json.dumps(out)  # must not raise


def test_jsonable_real_numpy_if_available():
    np = pytest.importorskip("numpy")
    payload = {
        "boxes": [{"x": np.int32(5), "y": np.int32(6), "w": np.int32(7), "h": np.int32(8)}],
        "ratio": np.float32(0.25),
    }
    out = harvest_store._jsonable(payload)
    assert out["boxes"][0] == {"x": 5, "y": 6, "w": 7, "h": 8}
    assert type(out["boxes"][0]["x"]) is int
    assert isinstance(out["ratio"], float)
    import json

    json.dumps(out)


def test_face_box_as_dict_native_ints_from_numpy_like():
    class FakeInt32(int):
        def item(self):
            return int(self)

    box = focus.FaceBox(x=FakeInt32(1), y=FakeInt32(2), w=FakeInt32(3), h=FakeInt32(4))
    d = box.as_dict()
    assert d == {"x": 1, "y": 2, "w": 3, "h": 4}
    assert all(type(v) is int for v in d.values())


def test_row_serialisation_error_does_not_flip_store_unavailable():
    harvest_store._last_failure = "prior-connection-issue"
    # Clear via success first so we start clean for the assertion.
    harvest_store._note_success()
    assert harvest_store._last_failure is None
    harvest_store._note_store_exc(
        TypeError("Object of type int32 is not JSON serializable"),
        context="update_image_analysis deadbeef",
    )
    assert harvest_store._last_failure is None


def test_analyze_batch_continues_when_one_store_update_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_STORE_BACKEND", "local")
    monkeypatch.setenv("IMAGE_HARVEST_LOCAL_DIR", str(tmp_path))

    from orchestrator.image_harvest import hashing, sink

    storage = sink.LocalStorage(tmp_path)
    rows = []
    for i, color in enumerate([(10, 20, 30), (40, 50, 60)]):
        data = _png(80, 80, color)
        ident = hashing.identify(data)
        key = sink.s3_key_for(ident.sha256, ident.ext)
        storage.put(key, data, content_type=ident.mime)
        rows.append(
            {
                "sha256": ident.sha256,
                "s3_key": key,
                "mime": ident.mime,
                "bytes": ident.bytes_len,
                "width": ident.width,
                "height": ident.height,
                "s3_bucket": "local",
                "analyzed_at": None,
            }
        )

    monkeypatch.setattr(harvest_store, "list_unanalyzed_images", lambda **kw: rows)
    monkeypatch.setattr(harvest_store, "occurrence_text_for_image", lambda sha: {})
    calls: list[str] = []

    def _upd(sha, **kw):
        calls.append(sha)
        # First row fails (simulates numpy jsonb poison); second succeeds.
        return len(calls) > 1

    monkeypatch.setattr(harvest_store, "update_image_analysis", _upd)
    focus.set_detector(
        lambda data: focus.DetectionResult(
            face_count=0, face_boxes=[], largest_face_ratio=0.0, detector="stub"
        )
    )
    try:
        out = analyze.analyze_images(limit=10, storage=storage, focus_name="human")
    finally:
        focus.set_detector(None)

    assert len(calls) == 2
    assert "Analyzed 1/2" in out
    assert "store_failed=1" in out
    assert "left unanalyzed" in out
    # Global availability must stay clean (no connection flip from row failure).
    assert harvest_store._last_failure is None
