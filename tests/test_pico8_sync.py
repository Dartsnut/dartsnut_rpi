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


def test_sync_pico8_favourites_writes_list_and_carts(tmp_path, monkeypatch):
    session = _Session(
        [
            _Response(text="<html>account</html>"),
            _Response(text=GHOSTWAVE_HTML),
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
            _Response(content=b"\x89PNG\r\n\x1a\ncart-bytes"),
        ],
        cookies={"s_uid": "112036"},
    )
    monkeypatch.setattr(pico8_sync.requests, "Session", lambda: session)

    result = pico8_sync.sync_pico8_favourites("secret-key", appdata_dir=tmp_path)

    assert result.ok is True
    assert result.cart_count == 1
    assert {"nfo": "1", "version": pico8_sync.PICO8_VERSION, "lid": "148521"} in session.params
    favs = (tmp_path / "favourites.txt").read_text(encoding="utf-8")
    assert favs == (
        "|ghostwave-0          |ghostwave            |1794   |Conor            "
        "|Ghost Wave           |2024-05-17 06:38:11\n"
    )
    cart_path = tmp_path / "bbs" / "carts" / "ghostwave-0.p8.png"
    mirror_path = tmp_path / "bbs" / "gh" / "ghostwave-0.p8.png"
    assert cart_path.read_bytes() == b"\x89PNG\r\n\x1a\ncart-bytes"
    assert mirror_path.read_bytes() == b"\x89PNG\r\n\x1a\ncart-bytes"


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


def test_sync_pico8_favourites_failed_nfo_writes_no_partial_cart(tmp_path, monkeypatch):
    session = _Session(
        [
            _Response(text="<html>account</html>"),
            _Response(text=GHOSTWAVE_HTML),
            _Response(status_code=500),
        ],
        cookies={"s_uid": "112036"},
    )
    monkeypatch.setattr(pico8_sync.requests, "Session", lambda: session)

    result = pico8_sync.sync_pico8_favourites("secret-key", appdata_dir=tmp_path)

    assert result.ok is False
    assert result.cart_count == 0
    assert (tmp_path / "favourites.txt").read_text(encoding="utf-8") == ""
    assert not (tmp_path / "bbs" / "carts" / "ghostwave-0.p8.png").exists()


def test_sync_pico8_favourites_failed_cart_download_writes_no_partial_cart(
    tmp_path, monkeypatch
):
    session = _Session(
        [
            _Response(text="<html>account</html>"),
            _Response(text=GHOSTWAVE_HTML),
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
            _Response(status_code=404),
            _Response(status_code=500),
        ],
        cookies={"s_uid": "112036"},
    )
    monkeypatch.setattr(pico8_sync.requests, "Session", lambda: session)

    result = pico8_sync.sync_pico8_favourites("secret-key", appdata_dir=tmp_path)

    assert result.ok is False
    assert result.cart_count == 0
    assert (tmp_path / "favourites.txt").read_text(encoding="utf-8") == ""
    assert not (tmp_path / "bbs" / "carts" / "ghostwave-0.p8.png").exists()


def test_sync_pico8_favourites_zero_byte_cart_keeps_existing_file(tmp_path, monkeypatch):
    existing = tmp_path / "bbs" / "carts" / "ghostwave-0.p8.png"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"old-cart")
    session = _Session(
        [
            _Response(text="<html>account</html>"),
            _Response(text=GHOSTWAVE_HTML),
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
            _Response(content=b""),
            _Response(content=b""),
        ],
        cookies={"s_uid": "112036"},
    )
    monkeypatch.setattr(pico8_sync.requests, "Session", lambda: session)

    result = pico8_sync.sync_pico8_favourites("secret-key", appdata_dir=tmp_path)

    assert result.ok is False
    assert existing.read_bytes() == b"old-cart"


def test_parse_favourites_from_html_reads_bbs_pid():
    favs = pico8_sync.parse_favourites_from_html(TITLE_MID_HTML)

    assert len(favs) == 1
    assert favs[0].pid == "190531"
    assert favs[0].mid == "Soulbound Re-Cursed"
    assert favs[0].title == "Soulbound Re-Cursed"


def test_sync_pico8_favourites_looks_up_nfo_by_bbs_pid(tmp_path, monkeypatch):
    session = _Session(
        [
            _Response(text="<html>account</html>"),
            _Response(text=TITLE_MID_HTML),
            _Response(
                text=(
                    "lid:soulbound_recursed-3\n"
                    "mid:190531\n"
                    "title:Soulbound Re-Cursed\n"
                    "author:lorandbehold\n"
                    "ts:2026-06-02 09:33:59\n"
                    "catsub:1794\n"
                )
            ),
            _Response(content=b"\x89PNG\r\n\x1a\ncart-bytes"),
        ],
        cookies={"s_uid": "112036"},
    )
    monkeypatch.setattr(pico8_sync.requests, "Session", lambda: session)

    result = pico8_sync.sync_pico8_favourites("secret-key", appdata_dir=tmp_path)

    assert result.ok is True
    assert result.cart_count == 1
    assert {"nfo": "1", "version": pico8_sync.PICO8_VERSION, "lid": "190531"} in session.params
    assert {"nfo": "1", "version": pico8_sync.PICO8_VERSION, "lid": "Soulbound Re-Cursed-0"} not in session.params
    favs = (tmp_path / "favourites.txt").read_text(encoding="utf-8")
    assert favs == (
        "|soulbound_recursed-3 |soulbound_recursed   |1794   |lorandbehold     "
        "|Soulbound Re-Cursed  |2026-06-02 09:33:59\n"
    )
    cart_path = tmp_path / "bbs" / "carts" / "soulbound_recursed-3.p8.png"
    mirror_path = tmp_path / "bbs" / "so" / "soulbound_recursed-3.p8.png"
    assert cart_path.read_bytes() == b"\x89PNG\r\n\x1a\ncart-bytes"
    assert mirror_path.read_bytes() == b"\x89PNG\r\n\x1a\ncart-bytes"


def test_sync_pico8_favourites_treats_nfo_lid_zero_as_missing(tmp_path, monkeypatch):
    session = _Session(
        [
            _Response(text="<html>account</html>"),
            _Response(text=TITLE_MID_HTML),
            _Response(text="lid:0\n"),
        ],
        cookies={"s_uid": "112036"},
    )
    monkeypatch.setattr(pico8_sync.requests, "Session", lambda: session)

    result = pico8_sync.sync_pico8_favourites("secret-key", appdata_dir=tmp_path)

    assert result.ok is False
    assert result.cart_count == 0
    assert (tmp_path / "favourites.txt").read_text(encoding="utf-8") == ""
    assert not (tmp_path / "bbs" / "carts" / "0.p8.png").exists()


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
    synced_lids = {
        line.split("|")[1].strip()
        for line in (tmp_path / "favourites.txt").read_text(encoding="utf-8").splitlines()
        if line.startswith("|")
    }
    website_titles = {fav.title for fav in website}

    assert result.ok is True, result.message
    assert result.cart_count == len(website)
    assert len(synced_lids) == len(website)
    written_titles = {
        line.split("|")[5].strip()
        for line in (tmp_path / "favourites.txt").read_text(encoding="utf-8").splitlines()
        if line.startswith("|")
    }
    assert written_titles == website_titles
