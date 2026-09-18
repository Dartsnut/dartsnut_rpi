import os
from pathlib import Path

import pytest

import pico8_sync


GHOSTWAVE_HTML = """
<script id=cart_data_script>
    pdat=[
    ['148521', 142306, `Ghost Wave`,"/bbs/thumbs/pico8_ghostwave-0.png",256,170.66666666667,"2024-05-17 06:46:20",63521,"Conor","2024-05-17 11:41:34",0,"",37,3,0,7,2,'0',[],2,4368,7,`ghostwave`,``],
    ];
</script>
"""

TITLE_MID_HTML = """
<script id=cart_data_script>
    pdat=[
    ['190531', 157148, `Soulbound Re-Cursed`,"/bbs/thumbs/pico8_soulbound_recursed-3.png",256,170.66666666667,"2026-05-28 14:03:59",11047,"lorandbehold","2026-06-04 17:08:02",0,"",42,10,0,7,2,'0',['puzzle', 'platformer'],2,21,7,`Soulbound Re-Cursed`,``],
    ];
</script>
"""

NUMERIC_THUMB_HTML = """
<script id=cart_data_script>
    pdat=[
    ['56575', 31864, `Mai-Chan's Sweet Buns`,"/bbs/thumbs/pico56576.png",256,170.66666666667,"2018-09-12 18:01:18",9308,"Krystman","2018-09-12 18:01:18",0,"",1,1,0,7,2,'0',[],2,1794,7,`Mai-Chan's Sweet Buns`,``],
    ];
</script>
"""

NO_THUMB_HTML = """
<script id=cart_data_script>
    pdat=[
    ['148521', 142306, `Ghost Wave`,"",256,170.66666666667,"2024-05-17 06:46:20",63521,"Conor","2024-05-17 11:41:34",0,"",37,3,0,7,2,'0',[],2,4368,7,`Ghost Wave`,``],
    ];
</script>
"""


class _Response:
    def __init__(self, *, text="", content=b"", status_code=200):
        self.text = text
        self.content = content
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _Session:
    def __init__(self, responses, cookies=None):
        self.responses = list(responses)
        self.cookies = cookies or {}
        self.urls = []
        self.params = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        self.params.append(kwargs.get("params"))
        if not self.responses:
            raise AssertionError(f"unexpected GET {url} params={kwargs.get('params')}")
        return self.responses.pop(0)


def test_lid_from_thumb_patterns():
    assert pico8_sync._lid_from_thumb("/bbs/thumbs/pico8_ghostwave-0.png") == "ghostwave-0"
    assert pico8_sync._lid_from_thumb("/bbs/thumbs/pico56576.png") == "56576"
    assert pico8_sync._lid_from_thumb("") == ""


def test_sync_pico8_favourites_writes_list_from_bbs_thumbs(tmp_path, monkeypatch):
    session = _Session(
        [
            _Response(text="<html>account</html>"),
            _Response(text=GHOSTWAVE_HTML),
        ],
        cookies={"s_uid": "112036"},
    )
    monkeypatch.setattr(pico8_sync.requests, "Session", lambda: session)

    result = pico8_sync.sync_pico8_favourites("secret-key", appdata_dir=tmp_path)

    assert result.ok is True
    assert result.cart_count == 1
    assert all(params is None or "nfo" not in (params or {}) for params in session.params)
    favs = (tmp_path / "favourites.txt").read_text(encoding="utf-8")
    assert favs == (
        "|ghostwave-0          |ghostwave            |4368   |Conor            "
        "|Ghost Wave           |2024-05-17 06:46:20\n"
    )
    assert not (tmp_path / "bbs").exists()


def test_sync_pico8_favourites_empty_page_writes_empty_list(tmp_path, monkeypatch):
    session = _Session(
        [
            _Response(text="<html>account</html>"),
            _Response(text="<script>pdat=[];</script>"),
        ],
        cookies={"s_uid": "112036"},
    )
    monkeypatch.setattr(pico8_sync.requests, "Session", lambda: session)

    result = pico8_sync.sync_pico8_favourites("secret-key", appdata_dir=tmp_path)

    assert result.ok is True
    assert result.cart_count == 0
    assert (tmp_path / "favourites.txt").read_text(encoding="utf-8") == ""


def test_sync_pico8_favourites_requires_login_cookie(tmp_path, monkeypatch):
    session = _Session([_Response(text="<html>account</html>")], cookies={})
    monkeypatch.setattr(pico8_sync.requests, "Session", lambda: session)

    result = pico8_sync.sync_pico8_favourites("secret-key", appdata_dir=tmp_path)

    assert result.ok is False
    assert "s_uid" in result.message


def test_sync_pico8_favourites_failed_nfo_writes_no_partial_list(tmp_path, monkeypatch):
    session = _Session(
        [
            _Response(text="<html>account</html>"),
            _Response(text=NO_THUMB_HTML),
            _Response(status_code=500),
        ],
        cookies={"s_uid": "112036"},
    )
    monkeypatch.setattr(pico8_sync.requests, "Session", lambda: session)

    result = pico8_sync.sync_pico8_favourites("secret-key", appdata_dir=tmp_path)

    assert result.ok is False
    assert result.cart_count == 0
    assert (tmp_path / "favourites.txt").read_text(encoding="utf-8") == ""


def test_parse_favourites_from_html_uses_thumb_lid_and_bbs_pid():
    favs = pico8_sync.parse_favourites_from_html(TITLE_MID_HTML)

    assert len(favs) == 1
    assert favs[0].pid == "190531"
    assert favs[0].lid == "soulbound_recursed-3"
    assert favs[0].mid == "soulbound_recursed"
    assert favs[0].title == "Soulbound Re-Cursed"


def test_parse_favourites_from_html_uses_numeric_thumb():
    favs = pico8_sync.parse_favourites_from_html(NUMERIC_THUMB_HTML)

    assert favs[0].lid == "56576"
    assert favs[0].mid == "56576"


def test_sync_pico8_favourites_skips_nfo_when_thumb_has_lid(tmp_path, monkeypatch):
    session = _Session(
        [
            _Response(text="<html>account</html>"),
            _Response(text=TITLE_MID_HTML),
        ],
        cookies={"s_uid": "112036"},
    )
    monkeypatch.setattr(pico8_sync.requests, "Session", lambda: session)

    result = pico8_sync.sync_pico8_favourites("secret-key", appdata_dir=tmp_path)

    assert result.ok is True
    assert result.cart_count == 1
    assert all(params is None or params.get("nfo") != "1" for params in session.params)
    favs = (tmp_path / "favourites.txt").read_text(encoding="utf-8")
    assert favs == (
        "|soulbound_recursed-3 |soulbound_recursed   |21     |lorandbehold     "
        "|Soulbound Re-Cursed  |2026-05-28 14:03:59\n"
    )


def test_sync_pico8_favourites_falls_back_to_nfo_without_thumb(tmp_path, monkeypatch):
    session = _Session(
        [
            _Response(text="<html>account</html>"),
            _Response(text=NO_THUMB_HTML),
            _Response(
                text=(
                    "lid:ghostwave-0\n"
                    "mid:ghostwave\n"
                    "title:ghostwave\n"
                    "author:Conor\n"
                    "ts:2024-05-17 06:38:11\n"
                    "catsub:1794\n"
                )
            ),
        ],
        cookies={"s_uid": "112036"},
    )
    monkeypatch.setattr(pico8_sync.requests, "Session", lambda: session)

    result = pico8_sync.sync_pico8_favourites("secret-key", appdata_dir=tmp_path)

    assert result.ok is True
    assert {"nfo": "1", "version": pico8_sync.PICO8_VERSION, "lid": "148521"} in session.params
    favs = (tmp_path / "favourites.txt").read_text(encoding="utf-8")
    assert "ghostwave-0" in favs


def test_sync_pico8_favourites_treats_nfo_lid_zero_as_missing(tmp_path, monkeypatch):
    session = _Session(
        [
            _Response(text="<html>account</html>"),
            _Response(text=NO_THUMB_HTML),
            _Response(text="lid:0\n"),
        ],
        cookies={"s_uid": "112036"},
    )
    monkeypatch.setattr(pico8_sync.requests, "Session", lambda: session)

    result = pico8_sync.sync_pico8_favourites("secret-key", appdata_dir=tmp_path)

    assert result.ok is False
    assert result.cart_count == 0
    assert (tmp_path / "favourites.txt").read_text(encoding="utf-8") == ""


@pytest.mark.integration
def test_live_lexaloffle_favourites_match_bbs_page(tmp_path):
    key = os.environ.get("PICO8_LIVE_KEY", "").strip()
    if not key:
        pytest.skip("PICO8_LIVE_KEY not set")

    login = pico8_sync.requests.Session()
    account = login.get(
        f"{pico8_sync.LEXALOFFLE_BASE}/games.php",
        params={"page": "my", "key": key},
        timeout=pico8_sync.HTTP_TIMEOUT,
    )
    account.raise_for_status()
    uid = str(login.cookies.get("s_uid") or "").strip()
    assert uid, "missing s_uid login cookie"

    page = login.get(
        f"{pico8_sync.LEXALOFFLE_BASE}/bbs/",
        params={"uid": uid, "mode": "carts", "list": "user_favourites"},
        timeout=pico8_sync.HTTP_TIMEOUT,
    )
    page.raise_for_status()
    website = pico8_sync.parse_favourites_from_html(page.text)
    assert website, "BBS favourites page parsed empty"

    result = pico8_sync.sync_pico8_favourites(key, appdata_dir=tmp_path)
    website_titles = {fav.title for fav in website}
    written_titles = {
        line.split("|")[5].strip()
        for line in (tmp_path / "favourites.txt").read_text(encoding="utf-8").splitlines()
        if line.startswith("|")
    }

    assert result.ok is True, result.message
    assert result.cart_count == len(website)
    assert written_titles == website_titles
    assert not any((tmp_path / "bbs").rglob("*.p8.png"))
