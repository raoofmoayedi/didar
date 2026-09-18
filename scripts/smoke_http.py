"""Read-only HTTP checks against the running local demonstration server."""

import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--require-live", action="store_true")
    parser.add_argument(
        "--login", action="store_true", help="Check the generated LOCAL demo operator"
    )
    args = parser.parse_args()
    origin = args.base_url.rstrip("/")
    parsed = urlsplit(origin)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username
        or parsed.password
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        parser.error(
            "This smoke check accepts only a loopback origin, with no URL path or credentials."
        )
    client = requests.Session()
    client.trust_env = False
    checked = []

    def get(path, expected=200):
        response = client.get(origin + path, timeout=20, allow_redirects=False)
        if response.status_code != expected:
            raise RuntimeError(f"{path}: expected HTTP {expected}, got {response.status_code}")
        checked.append(path)
        return response

    assert get("/api/health/").json()["database"] == "ok"
    get("/")
    get("/search/?q=NOVA")
    get("/static/css/site.css")
    get("/static/js/main.js")
    results = get("/api/search/").json()
    products = list(results["results"])
    for page in range(2, results["pages"] + 1):
        products.extend(get(f"/api/search/?page={page}").json()["results"])
    assert len(products) == results["count"] > 0
    assert len({p["id"] for p in products}) == len(products)
    live_products = [p for p in products if not p["is_demo"]]
    if args.require_live:
        assert live_products, "No real products in the public catalog"
    live_photos = 0
    multi_store_products = 0
    categories = set()
    phones = []
    for product in products:
        pk = product["id"]
        get(f"/product/{pk}/")
        detail = get(f"/api/products/{pk}/?registration=any").json()
        history = get(f"/api/products/{pk}/history/?registration=any").json()
        assert detail["is_demo"] == product["is_demo"]
        assert detail["store_count"] == len({o["store_slug"] for o in detail["offers"]})
        assert all(o["price"] > 0 and o["currency"] == "IRT" for o in detail["offers"])
        if detail["offers"]:
            assert detail["min_price"] == min(o["price"] for o in detail["offers"])
        dates = [r["day"] for r in history["history"]]
        assert dates == sorted(set(dates))
        if not detail["is_demo"]:
            live_photos += bool(detail["image_url"])
            multi_store_products += detail["store_count"] >= 2
        category = product["category"]
        # The API exposes the category as a slug.
        categories.add(category)
        if category == "phone":
            phones.append(str(pk))
    assert len(categories) == 10
    for category in categories:
        get(f"/category/{category}/")
    get("/compare/?ids=" + ",".join(phones[:2]))
    get("/search/?min_price=bad", expected=400)
    get("/search/?q=" + requests.utils.quote("گوشی تا ۱.۲.۳ میلیون"))
    get("/operations/", expected=302)

    if args.login:
        path = Path(__file__).resolve().parents[1] / "data" / "demo-credentials.txt"
        values = dict(
            line.split(": ", 1)
            for line in path.read_text(encoding="utf-8").splitlines()
            if ": " in line
        )
        login = get("/accounts/login/")
        token = BeautifulSoup(login.text, "html.parser").select_one(
            "input[name=csrfmiddlewaretoken]"
        )["value"]
        response = client.post(
            origin + "/accounts/login/",
            data={
                "username": values["Username"],
                "password": values["Password"],
                "csrfmiddlewaretoken": token,
                "next": "/operations/",
            },
            headers={"Referer": origin + "/accounts/login/"},
            timeout=20,
            allow_redirects=False,
        )
        if response.status_code != 302:
            raise RuntimeError("Local demo login failed; credentials were not printed.")
        get("/operations/")
        get("/admin/")
    print(
        json.dumps(
            {
                "status": "passed",
                "pages_checked": len(checked),
                "products": len(products),
                "categories": len(categories),
                "staff_login_checked": args.login,
                "live_products": len(live_products),
                "live_products_with_photos": live_photos,
                "live_multi_store_products": multi_store_products,
            }
        )
    )


if __name__ == "__main__":
    main()
