import re

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

from .conftest import TEST_BOT_USERNAME


def test_home_and_catalog_render(client):
    assert client.get("/").status_code == 200
    response = client.get("/tours")
    assert response.status_code == 200
    assert "Грузия — авиатур" in response.text
    assert "Южная Испания" in response.text


def test_catalog_hides_finished_tour(client):
    html = client.get("/tours").text
    assert "/tours/burgundy_2026_11" not in html
    assert "/tours/valkenburg_2026_12" in html  # 5–6 декабря ещё впереди при TODAY = 21.11


def test_every_catalog_card_opens_own_page(client):
    html = client.get("/tours").text
    links = set(re.findall(r'href="/tours/([A-Za-z0-9_-]+)"', html))
    assert len(links) >= 4
    for code in links:
        page = client.get(f"/tours/{code}")
        assert page.status_code == 200
        assert f"https://t.me/{TEST_BOT_USERNAME}?start={code}" in page.text


def test_tour_page_content(client):
    html = client.get("/tours/georgia_2027_03").text
    assert "Оставить заявку" in html
    assert "900 €" in html and "1 060 €" in html
    assert "Chateau Fort de Manavi" in html
    assert "chip-demo" not in html  # даты Грузии из источника


def test_demo_dates_are_marked(client):
    from sqlalchemy import update
    from app.database import session_scope
    from app.models import Tour
    assert "chip-demo" not in client.get("/tours/andalusia_2027_03").text  # даты из публикации
    with session_scope() as session:
        session.execute(update(Tour).where(Tour.tour_code == "andalusia_2027_03").values(dates_are_demo=True))
    assert "chip-demo" in client.get("/tours/andalusia_2027_03").text


def test_finished_and_unknown_tours_return_404(client):
    assert client.get("/tours/burgundy_2026_11").status_code == 404
    assert client.get("/tours/no_such_tour").status_code == 404


def test_apply_button_disabled_without_bot_username(settings):
    no_bot = Settings(**{**settings.__dict__, "bot_username": ""})
    with TestClient(create_app(no_bot)) as test_client:
        html = test_client.get("/tours/georgia_2027_03").text
    assert "t.me/" not in html
    assert "btn-disabled" in html


def test_no_payment_details_on_site(client):
    for path in ["/", "/tours", "/tours/georgia_2027_03", "/tours/lisbon_2027_01"]:
        html = client.get(path).text.lower()
        assert "paypal" not in html
        assert "iban" not in html
        assert "@gmx" not in html


def test_catalog_sorting(client):
    def codes(html):
        grid = html.split('id="catalog-grid"', 1)[1].split("</section>", 1)[0]
        return re.findall(r'href="/tours/([A-Za-z0-9_-]+)"', grid)
    nearest = codes(client.get("/tours").text)
    latest = codes(client.get("/tours", params={"sort": "latest"}).text)
    assert nearest[0] == "valkenburg_2026_12"
    assert latest == list(reversed(nearest))
    assert codes(client.get("/tours", params={"sort": "bogus"}).text) == nearest


def test_info_pages_render(client):
    how = client.get("/how")
    assert how.status_code == 200
    assert "Частые вопросы" in how.text
    assert f"https://t.me/{TEST_BOT_USERNAME}" in how.text
    about = client.get("/about")
    assert about.status_code == 200
    assert "Куда мы ездим" in about.text


def test_placeholder_has_no_caption_and_own_color(client):
    html = client.get("/tours").text
    assert "фото будет добавлено" not in html
    hues = set(re.findall(r'placeholder" style="--h: (\d+)"', html))
    assert len(hues) >= 2  # Грузия и Франция — разные оттенки


def test_unlisted_tour_hidden_from_catalog_but_direct_link_works(client):
    assert '/tours/bamberg_2026_12"' not in client.get("/tours").text
    assert '/tours/bamberg_2026_12"' not in client.get("/").text
    page = client.get("/tours/bamberg_2026_12")
    assert page.status_code == 200
    assert "Тура нет в каталоге" in page.text
    assert f"https://t.me/{TEST_BOT_USERNAME}?start=bamberg_2026_12" in page.text


def test_unknown_page_returns_html_404(client):
    response = client.get("/xyz", headers={"accept": "text/html"})
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")
    assert "Страница не найдена" in response.text
    assert 'href="/tours"' in response.text


def test_machine_404_stays_json(client):
    assert client.get("/static/nope.css").headers["content-type"].startswith("application/json")
    api_like = client.get("/xyz", headers={"accept": "application/json"})
    assert api_like.status_code == 404
    assert api_like.json() == {"detail": "Not Found"}
    assert client.get("/health").json() == {"status": "ok"}


def test_format_cards_link_to_filtered_catalog(client):
    html = client.get("/").text
    assert '<a class="format" href="/tours#plane"' in html
    catalog = client.get("/tours").text
    assert '<option value="plane">' in catalog and 'data-kinds=' in catalog and 'data-month=' in catalog


def test_home_has_no_unconfirmed_claims(client):
    text = client.get("/").text + client.get("/about").text
    for phrase in ["на русском языке", "получают инфолист", "сопровождает руководитель",
                   "Путешествия, в которые хочется вернуться", "аэропортов Хан или Карлсруэ"]:
        assert phrase not in text
    assert "Групповые поездки из Франкфурта и Майнца" in text


def test_base_path_prefixes_all_internal_links(settings):
    prefixed = Settings(**{**settings.__dict__, "base_path": "/naomi-tours-demo"})
    with TestClient(create_app(prefixed)) as test_client:
        for path in ["/", "/tours", "/tours/georgia_2027_03", "/how", "/about"]:
            html = test_client.get(path).text
            internal = re.findall(r'(?:href|src|action)="(/[^"]*)"', html)
            assert internal, path
            assert all(link.startswith("/naomi-tours-demo/") for link in internal), path


def test_organizer_block_only_when_configured(client, settings):
    assert "Организатор:" not in client.get("/about").text
    with_org = Settings(**{**settings.__dict__, "organizer_name": "Тестовый организатор"})
    with TestClient(create_app(with_org)) as test_client:
        assert "Тестовый организатор" in test_client.get("/about").text


def test_static_export(tmp_path, settings, monkeypatch):
    from app import export_static
    monkeypatch.setattr(export_static, "load_settings", lambda: settings)
    out = tmp_path / "site"
    written = export_static.export(out, "/naomi-tours-demo", database_url=settings.database_url)
    for page in ["index.html", "tours/index.html", "tours/latest/index.html", "how/index.html",
                 "about/index.html", "404.html", "tours/georgia_2027_03/index.html",
                 "tours/lisbon_2027_01/index.html"]:
        assert page in written and (out / page).exists(), page
    # Начавшийся тур (21.11.2026 Бургундия 2026 идёт) не в каталоге, но по старой ссылке — понятная
    # страница, а не общая 404.
    closed_page = (out / "tours/burgundy_2026_11/index.html").read_text(encoding="utf-8")
    assert "Тур уже идёт" in closed_page
    assert "burgundy_2026_11" not in (out / "tours/index.html").read_text(encoding="utf-8")
    assert (out / "static/css/style.css").exists() and (out / ".nojekyll").exists()
    catalog = (out / "tours/index.html").read_text(encoding="utf-8")
    assert 'href="/naomi-tours-demo/tours/georgia_2027_03"' in catalog
    assert 'data-url="/naomi-tours-demo/tours/latest/"' in catalog
    assert "Страница не найдена" in (out / "404.html").read_text(encoding="utf-8")



def test_started_and_finished_tour_pages(client, monkeypatch):
    from datetime import date
    from app.services import tours as tour_service
    monkeypatch.setattr(tour_service, "current_date", lambda: date(2027, 3, 22))  # Грузия идёт
    running = client.get("/tours/georgia_2027_03")
    assert running.status_code == 404 and "Тур уже идёт" in running.text
    finished = client.get("/tours/andalusia_2027_03")
    assert finished.status_code == 404 and "Тур завершился" in finished.text


def test_og_tags_and_favicon(client):
    html = client.get("/tours/andalusia_2027_03").text
    assert 'property="og:title" content="Авиа — Южная Испания (Андалусия) — групповой тур из Германии | Naomi Tours"' in html
    assert 'property="og:image" content="http://testserver/static/images/andalusia.jpg"' in html
    assert 'name="description"' in html and "favicon.svg" in html
    assert client.get("/static/favicon.svg").status_code == 200


def test_route_not_repeated_when_subtitle_lists_it(client):
    assert 'class="route"' not in client.get("/tours/georgia_2027_03").text  # маршрут = подзаголовок
    assert 'class="route"' in client.get("/tours/andalusia_2027_03").text  # в бейджах есть Сетениль


def test_no_internal_notes_on_public_pages(client):
    for path in ["/", "/tours", "/tours/lisbon_2027_01", "/tours/georgia_2027_03"]:
        assert "более ранней публикации" not in client.get(path).text
    for path in ["/tours/croatia_2027_06", "/tours/lloret_2027_07", "/tours/erfurt_2026_12"]:
        html = client.get(path).text
        assert "+49" not in html and "hes.irina" not in html and "Laperie" not in html


def test_next_trip_prefers_tour_with_photo(client):
    import re
    html = client.get("/").text
    title = re.search(r'class="next-trip-title">([^<]+)<', html).group(1)
    assert title == "Рождественский Эрфурт"  # ближайший тур с фото


def test_canonical_is_full_page_url_and_titles_describe_activity(client):
    home = client.get("/").text
    assert '<link rel="canonical" href="http://testserver/">' in home
    assert "<title>Групповые туры из Франкфурта и Майнца | Naomi Tours</title>" in home
    catalog = client.get("/tours", params={"sort": "latest"}).text
    assert '<link rel="canonical" href="http://testserver/tours/">' in catalog
    tour = client.get("/tours/andalusia_2027_03").text
    assert '<link rel="canonical" href="http://testserver/tours/andalusia_2027_03/">' in tour
    missing = client.get("/no-such-page")
    assert missing.status_code == 404 and 'rel="canonical"' not in missing.text
