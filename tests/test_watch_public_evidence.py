import json

import pytest
from bs4 import BeautifulSoup

from catalog.models import Source
from catalog.comparison_identity import comparison_identity
from ingestion.crawlers import JSONLDCrawler
from ingestion.identity_evidence import title_claims
from ingestion.public_product_evidence import verified_watch_offer_options, watch_catalog_evidence
from ingestion.services import _prepare


TITLE = 'ساعت هوشمند سامسونگ مدل Galaxy Watch 7 44mm L310'
URL = 'https://example.com/product/123'


def test_watch_size_title_does_not_certify_strap_or_multiple_sizes():
    assert any(c['field'] == 'case_mm' and c['value'] == '44 mm' for c in title_claims('watch', TITLE, 'title'))
    for title in ('ساعت هوشمند مدل X 40mm یا 44mm', 'ساعت هوشمند مدل X بند 44mm'):
        assert not any(c['field'] == 'case_mm' for c in title_claims('watch', title, 'title'))


def test_watch_panel_scopes_rows_and_requires_matching_heading():
    html = f'''<main><h1>{TITLE}</h1><table class="table-attributes"><tr><td>جنس بدنه</td><td>آلومینیوم</td></tr></table>
    <aside><table class="table-attributes"><tr><td>قطر قاب</td><td>99mm</td></tr></table></aside></main>'''
    soup = BeautifulSoup(html, 'html.parser')
    rows = watch_catalog_evidence(soup, TITLE, 'shopfa')
    assert [(row['label'], row['value']) for row in rows] == [('جنس بدنه', 'آلومینیوم')]
    assert watch_catalog_evidence(soup, 'Another product', 'shopfa') == []


def test_shopfa_color_warranty_options_are_explicit_and_sku_bound():
    html = f'<main><h1>{TITLE}</h1><select name="variant"><option value="5">سبز</option></select></main>'
    soup = BeautifulSoup(html, 'html.parser')
    product = {'offers': {'offers': [{'sku': '5', 'name': TITLE + ' - سبز / بدون گارانتی'}]}}
    assert verified_watch_offer_options(soup, product, TITLE)
    product['offers']['offers'][0]['name'] = TITLE + ' - 40mm / بدون گارانتی'
    assert not verified_watch_offer_options(soup, product, TITLE)
    product['offers']['offers'][0]['name'] = TITLE + ' - سبز / بدون گارانتی'
    soup.select_one('option')['value'] = '6'
    assert not verified_watch_offer_options(soup, product, TITLE)


@pytest.mark.django_db
def test_configured_watch_parser_preserves_observed_exact_fields():
    from catalog.models import Category
    Category.objects.get_or_create(slug='watch', defaults={'name': 'Watch'})
    source = Source(base_url='https://example.com', adapter='jsonld', config={'watch_spec_layout': 'shopfa'})
    product = {'@context': 'https://schema.org', '@type': 'Product', 'sku': '123', 'name': TITLE,
               'brand': {'@type': 'Brand', 'name': 'Samsung'}, 'image': URL + '.jpg',
               'offers': {'@type': 'Offer', 'price': 1000000, 'priceCurrency': 'IRR', 'availability': 'https://schema.org/InStock'}}
    html = '<script type="application/ld+json">' + json.dumps(product) + f'''</script><main><h1>{TITLE}</h1>
        <table class="table-attributes"><tr><td>جنس بدنه</td><td>آلومینیوم</td></tr>
        <tr><td>نوع اتصال شبکه</td><td>LTE</td></tr><tr><td>قطر قاب</td><td>44 میلی‌متر</td></tr></table></main>'''
    record = list(JSONLDCrawler(source).parse_html(html, URL, {'category': 'watch'}))[0]
    _, prepared, _ = _prepare(source, record)
    variant, offer = prepared[0]
    identity = comparison_identity('watch', variant['brand'], variant['model'], variant['attributes'], title=variant['title'])
    assert identity.eligible, (identity.missing, identity.errors, variant)
    assert variant['attributes']['case_mm'] == 44
    assert variant['attributes']['connectivity'] == 'cellular'
    assert variant['attributes']['case_material'] == 'aluminum'
    assert offer['price_toman'] == 100000
