"""SPA serving: the control plane dogfoods the single-container model by serving
the built React app, with client-side routes falling back to index.html."""
import pytest

from koyracloud.app import WEB_DIST


@pytest.mark.skipif(not WEB_DIST.is_dir(), reason="web/dist not built")
def test_root_serves_index_html(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "<div id=\"root\">" in r.text


@pytest.mark.skipif(not WEB_DIST.is_dir(), reason="web/dist not built")
def test_client_route_falls_back_to_index(client):
    r = client.get("/apps/123")
    assert r.status_code == 200
    assert "<!doctype html>" in r.text.lower()


@pytest.mark.skipif(not (WEB_DIST / "app.html").is_file(), reason="web/dist not prerendered")
def test_dashboard_routes_get_the_bare_shell(client):
    # Dashboard paths get app.html (no GA tag, #132), not the prerendered
    # landing page that "/" serves.
    shell = (WEB_DIST / "app.html").read_text()
    for path in ("/apps/123", "/apps/new", "/team"):
        r = client.get(path)
        assert r.status_code == 200
        assert r.text == shell
        assert "googletagmanager" not in r.text
    assert client.get("/").text != shell


@pytest.mark.skipif(not WEB_DIST.is_dir(), reason="web/dist not built")
def test_api_not_shadowed_by_spa(client):
    # /api routes still resolve even with the SPA catch-all registered
    assert client.get("/api/health").json() == {"status": "ok"}


@pytest.mark.skipif(
    not (WEB_DIST / "blog" / "self-hosted-paas-docker-swarm" / "index.html").is_file(),
    reason="blog not prerendered",
)
def test_prerendered_route_serves_directory_index(client):
    # A prerendered directory route (/blog/<slug>) serves its <dir>/index.html
    # — real server-side content + per-route title — not the bare SPA shell.
    r = client.get("/blog/self-hosted-paas-docker-swarm")
    assert r.status_code == 200
    assert "<title>Self-hosted PaaS on Docker Swarm: what you get</title>" in r.text
    assert '"@type":"BlogPosting"' in r.text


@pytest.mark.skipif(not WEB_DIST.is_dir(), reason="web/dist not built")
def test_unknown_xml_paths_are_404_not_the_shell(client):
    for path in ("/sitemap-index.xml", "/page-sitemap.xml", "/no-such-file.xml"):
        assert client.get(path).status_code == 404


@pytest.mark.skipif(not (WEB_DIST / "sitemap.xml").is_file(), reason="sitemap not generated")
def test_real_sitemap_still_served(client):
    r = client.get("/sitemap.xml")
    assert r.status_code == 200
    assert "xml" in r.headers["content-type"]


@pytest.mark.skipif(not (WEB_DIST / "blog" / "rss.xml").is_file(), reason="feed not generated")
def test_sitemap_and_feed_list_every_local_slug(client):
    import re
    from pathlib import Path

    index = (Path(__file__).resolve().parents[2] / "web" / "src" / "posts" / "index.js").read_text()
    slugs = re.findall(r'^\s*slug:\s*"([^"]+)"', index, re.M)
    assert slugs
    sitemap = client.get("/sitemap.xml").text
    feed = client.get("/blog/rss.xml").text
    for s in slugs:
        assert f"https://koyracloud.com/blog/{s}" in sitemap
        assert f"https://koyracloud.com/blog/{s}" in feed
