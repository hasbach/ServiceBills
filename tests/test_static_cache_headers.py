import pytest
from flask_jwt_extended import create_access_token


@pytest.fixture
def spa_client(app, client, monkeypatch, tmp_path):
    monkeypatch.setattr(app, "static_folder", str(tmp_path))
    for filename in (
        "index.html",
        "service-worker.js",
        "favicon.ico",
        "static/js/main.707050eb.js",
        "static/css/main.0123abcd.css",
    ):
        file = tmp_path / filename
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(filename, encoding="utf-8")
    return client


@pytest.mark.parametrize("filename", ["js/main.707050eb.js", "css/main.0123abcd.css"])
def test_hashed_spa_assets_are_immutable(spa_client, filename):
    response = spa_client.get(f"/static/{filename}")

    assert response.status_code == 200
    assert response.get_data(as_text=True) == f"static/{filename}"
    assert response.headers["Cache-Control"] == "public, max-age=31536000, immutable"


@pytest.mark.parametrize(
    "url",
    ["/", "/index.html", "/service-worker.js", "/manifest.json", "/payments", "/static/js/missing.js"],
)
def test_spa_entry_points_are_not_stored(spa_client, url):
    response = spa_client.get(url)

    assert response.status_code == 200
    assert response.cache_control.no_store
    assert not response.cache_control.immutable


def test_unversioned_public_asset_still_revalidates(spa_client):
    response = spa_client.get("/favicon.ico")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-cache"


def test_upload_still_revalidates(app, client, monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "UPLOAD_FOLDER", str(tmp_path))
    (tmp_path / "receipt.txt").write_text("receipt", encoding="utf-8")
    token = create_access_token(identity="1")

    response = client.get("/uploads/receipt.txt", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-cache"
