"""Bounded, product-scoped evidence from common public HTML markup."""

import json
import re

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from catalog.profiles import normalize_brand, normalize_text

MAX_TEXT = 4000
MAX_PROPERTIES = 200
_SPEC_LABELS = {
    "specs",
    "specification",
    "specifications",
    "technical specifications",
    "technical details",
    "product specifications",
    "product attributes",
    "woocommerce product attributes",
    "product details",
    "مشخصات",
    "مشخصات فنی",
    "مشخصات محصول",
    "ویژگی های محصول",
    "جدول مشخصات",
}
_DESCRIPTION_LABELS = {
    "description",
    "product description",
    "about this product",
    "توضیحات",
    "توضیحات محصول",
    "معرفی محصول",
}
_OTHER_PRODUCT_LABELS = re.compile(
    r"(?:^|[\s_-])(?:related|recommend(?:ed|ation)?|upsell|crosssell|compare|comparison|reviews?)(?:$|[\s_-])",
    re.I,
)
_OTHER_PRODUCT_HEADINGS = {
    "related products",
    "recommended products",
    "similar products",
    "you may also like",
    "product comparison",
    "customer reviews",
    "محصولات مرتبط",
    "محصولات مشابه",
    "محصولات پیشنهادی",
    "مقایسه محصولات",
    "نظرات کاربران",
}
_OPTION_INPUT = re.compile(
    r"^(?:attribute[_-]|(?:storage|ram|memory|capacity|size|model|region|registration|sim|package|variant|variation|color|colour|edition|style)(?:$|[_-]))",
    re.I,
)


def _marker(tag):
    classes = tag.get("class", [])
    return " ".join([str(tag.get("id", "")), *classes])


def _hidden(tag):
    return (
        tag.name in {"script", "style", "template", "noscript", "select", "option"}
        or tag.has_attr("hidden")
        or str(tag.get("aria-hidden", "")).lower() == "true"
        or re.search(
            r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b",
            tag.get("style", ""),
            re.I,
        )
    )


def _item_types(tag):
    return {token.rstrip("/").rsplit("/", 1)[-1] for token in str(tag.get("itemtype", "")).split()}


def _product_scope(tag):
    return tag.has_attr("itemscope") and bool(_item_types(tag) & {"Product", "ProductGroup"})


def _other_section(tag):
    if _OTHER_PRODUCT_LABELS.search(_marker(tag)):
        return True
    heading = tag.find(["h2", "h3", "h4", "h5"], recursive=False)
    return bool(
        heading and normalize_text(heading.get_text(" ", strip=True)) in _OTHER_PRODUCT_HEADINGS
    )


def _within_product(tag, root):
    """Exclude secondary products, hidden markup and recommendation/review content."""
    for parent in (tag, *tag.parents):
        if not isinstance(parent, Tag):
            continue
        if _hidden(parent) or parent.name in {"aside", "nav", "footer"} or _other_section(parent):
            return False
        if parent is root:
            return True
        if _product_scope(parent):
            return False
    return False


def _visible_text(tag, root):
    parts = [
        str(node).strip()
        for node in tag.descendants
        if isinstance(node, NavigableString)
        and not isinstance(node, Comment)
        and node.parent is not None
        and _within_product(node.parent, root)
    ]
    return " ".join(part for part in parts if part)


def _field_value(tag):
    return str(tag.get("content") or tag.get("value") or tag.get_text(" ", strip=True)).strip()


def _primary_schema_scopes(soup):
    return [
        tag
        for tag in soup.select("[itemscope][itemtype]")
        if _product_scope(tag) and _within_product(tag, tag) and _within_product(tag.parent, soup)
    ]


def _schema_scope(scopes, sku, title):
    matches = []
    for tag in scopes:
        if "ProductGroup" in _item_types(tag):
            continue
        ids = {
            _field_value(field)
            for field in tag.select('[itemprop~="sku"]')
            if _within_product(field, tag)
        }
        names = {
            normalize_text(_field_value(field))
            for field in tag.select('[itemprop~="name"]')
            if _within_product(field, tag)
        }
        if (sku and ids == {sku}) or (not ids and names == {normalize_text(title)}):
            matches.append(tag)
    return matches[0] if len(matches) == 1 else None


def _main_scope(soup, title):
    regions = soup.select('main, [role="main"]')
    if len(regions) != 1:
        return None
    root = regions[0]
    if not _within_product(root, soup):
        return None
    headings = [heading for heading in root.find_all("h1") if _within_product(heading, root)]
    if len(headings) != 1 or normalize_text(_visible_text(headings[0], root)) != normalize_text(
        title
    ):
        return None
    return root


def _has_options(root):
    if root.select_one(".variations_form, [data-product_variations]"):
        return True
    for node in root.select("select[name], input[name][type=radio]"):
        name = str(node.get("name", ""))
        if not _OPTION_INPUT.match(name):
            continue
        if (
            node.name == "input"
            or len([option for option in node.find_all("option") if option.get("value")]) > 1
        ):
            return True
    return False


def _label(value):
    return normalize_text(value).replace("-", " ").replace("_", " ").strip()


def _section_matches(tag, root, labels):
    """Require a matching caption, heading or semantic container name."""
    for parent in (tag, *tag.parents):
        if parent is root or not isinstance(parent, Tag):
            break
        if _label(parent.get("id", "")) in labels or any(
            _label(value.replace("_", " ")) in labels for value in parent.get("class", [])
        ):
            return True
        if parent.name == "table":
            caption = parent.find("caption", recursive=False)
            if caption and _label(_visible_text(caption, root)) in labels:
                return True
        heading = parent.find(["h2", "h3", "h4", "h5"], recursive=False)
        if heading and _label(_visible_text(heading, root)) in labels:
            return True
        previous = parent.find_previous_sibling()
        if (
            previous
            and previous.name in {"h2", "h3", "h4", "h5"}
            and _label(_visible_text(previous, root)) in labels
        ):
            return True
    return False


def _row(label_tag, value_tag, root, source):
    if not _within_product(label_tag, root) or not _within_product(value_tag, root):
        return None
    if label_tag.find(["table", "dl"]) or value_tag.find(["table", "dl", "input", "select"]):
        return None
    label, value = (_visible_text(tag, root) for tag in (label_tag, value_tag))
    if 0 < len(label) <= 160 and 0 < len(value) <= 1000:
        return {"label": label, "value": value, "source": source}
    return None


def _specification_rows(root):
    rows = []
    for index, container in enumerate(root.find_all(["table", "dl"])):
        if not _within_product(container, root) or not _section_matches(
            container, root, _SPEC_LABELS
        ):
            continue
        path = f"html.product.{container.name}[{index}]"
        if container.name == "table":
            for row_index, row in enumerate(container.find_all("tr")):
                cells = row.find_all(["th", "td"], recursive=False)
                if (
                    row.find_parent("table") is container
                    and len(cells) == 2
                    and cells[1].name == "td"
                ):
                    observation = _row(*cells, root, f"{path}.row[{row_index}]")
                    if observation:
                        rows.append(observation)
        else:
            for row_index, term in enumerate(container.find_all("dt")):
                value = term.find_next_sibling()
                if term.find_parent("dl") is container and value and value.name == "dd":
                    observation = _row(term, value, root, f"{path}.row[{row_index}]")
                    if observation:
                        rows.append(observation)
        if len(rows) > MAX_PROPERTIES:
            return []
    return rows


def _description_text(root):
    observations = []
    captured = []
    for index, node in enumerate(root.find_all(["div", "section", "article", "p"])):
        if not _within_product(node, root) or any(parent in captured for parent in node.parents):
            continue
        # A description boundary must be explicit. Avoid capturing a whole product
        # card because it merely contains a description tab somewhere inside.
        explicit = "description" in str(node.get("itemprop", "")).split() or any(
            _label(key.replace("_", " ")) in _DESCRIPTION_LABELS
            for key in [str(node.get("id", "")), *node.get("class", [])]
        )
        heading = node.find(["h2", "h3", "h4", "h5"], recursive=False)
        if not explicit and not (
            heading and _label(_visible_text(heading, root)) in _DESCRIPTION_LABELS
        ):
            continue
        text = _bounded_description(node, root)
        if text and not node.find(["table", "dl", "form", "select"]):
            captured.append(node)
            observations.append({"source": f"html.product.description[{index}]", "text": text})
        if len(observations) >= 3:
            break
    return observations


def selected_html_evidence(soup, *, sku, title):
    """Only attach visible evidence from an identifiable single product scope."""
    if not title:
        return [], [], False
    scopes = _primary_schema_scopes(soup)
    root = _schema_scope(scopes, sku, title)
    if scopes and root is None:
        # Explicit page product scopes contradict or fail to identify the
        # JSON-LD item. Do not treat either description as selected SKU proof.
        return [], [], True
    if root is None:
        root = _main_scope(soup, title)
    # Variant selection can be present without an identifiable primary DOM scope.
    # Keep the option guard page-wide when the exact scope couldn't be found.
    unresolved = _has_options(root if root is not None else soup)
    if root is None or unresolved:
        return [], [], unresolved
    return _specification_rows(root), _description_text(root), False


def watch_catalog_evidence(soup, title, layout):
    """Read the explicitly configured watch specification panel, not related cards.

    A layout describes observed merchant markup, never a model's specifications.
    Require one main region, the selected heading and one specification panel.
    """
    regions = soup.select('main, [role="main"]')
    if len(regions) != 1 or not title:
        return []
    root = regions[0]
    headings = [h for h in root.find_all("h1") if _within_product(h, root) and
                normalize_text(_visible_text(h, root)) == normalize_text(title)]
    if len(headings) != 1:
        return []
    layouts = {
        "lipak": ("section#features", '[role="row"]', '[role="cell"]'),
        "shopfa": ("table.table-attributes", "tr", "td, th"),
    }
    if layout not in layouts:
        return []
    panel_selector, row_selector, cell_selector = layouts[layout]
    panels = [p for p in root.select(panel_selector) if _within_product(p, root)]
    if len(panels) != 1:
        return []
    rows = []
    for index, row in enumerate(panels[0].select(row_selector)):
        cells = row.select(cell_selector)
        if len(cells) == 2 and all(cell.parent is row for cell in cells):
            observation = _row(*cells, root, f"html.product.watch_specs[{index}]")
            if observation:
                rows.append(observation)
    return bounded_property_rows(rows)


def verified_watch_offer_options(soup, product, title):
    """Shopfa can expose a variant selector for color/warranty only.

    Prove every option belongs to an explicitly named offer of the same product;
    do not resolve arbitrary or unlabeled option selectors.
    """
    from catalog.colors import COLOR_ALIASES, normalize_color

    aggregate = product.get("offers")
    offers = aggregate.get("offers") if isinstance(aggregate, dict) else None
    if not isinstance(offers, list) or not offers:
        return False
    ids = set()
    for offer in offers:
        if not isinstance(offer, dict) or not offer.get("sku"):
            return False
        name = normalize_text(offer.get("name", ""))
        prefix = normalize_text(title) + " - "
        if not name.startswith(prefix):
            return False
        parts = name[len(prefix):].split(" / ")
        if len(parts) != 2 or normalize_color(parts[0]) not in COLOR_ALIASES:
            return False
        if not re.fullmatch(r"(?:بدون گارانتی|گارانتی[^/]{0,70}|\d+ ماه\s*گارانتی[^/]{0,70})", parts[1]):
            return False
        ids.add(str(offer["sku"]))
    controls = [node for node in soup.select('main select[name], main input[name][type=radio]')
                if _OPTION_INPUT.match(str(node.get("name", "")))]
    if not controls:
        return False
    for node in controls:
        if node.name != "select" or not re.fullmatch(r"variants?", str(node.get("name", "")), re.I):
            return False
        values = {str(o["value"]) for o in node.select('option[value]') if o["value"]}
        if values != ids:
            return False
    return True


def _bounded_description(node, root):
    paragraphs = [
        _visible_text(block, root)
        for block in node.find_all(["p", "li"])
        if _within_product(block, root) and not block.find(["p", "li"])
    ]
    text = "\n".join(paragraph for paragraph in paragraphs if paragraph) or _visible_text(
        node, root
    )
    # A truncated phrase can falsely certify one of several configurations.
    # Skip oversized prose rather than turning its prefix into source evidence.
    return text.strip() if len(text) <= MAX_TEXT else ""


def schema_description(value):
    if not isinstance(value, str) or not value.strip():
        return []
    if re.search(r"</?[a-zA-Z][^>]*>", value):
        fragment = BeautifulSoup(value, "html.parser")
        text = _bounded_description(fragment, fragment)
    else:
        text = value.strip()
    return (
        [{"source": "schema.product.description", "text": text}]
        if 0 < len(text) <= MAX_TEXT
        else []
    )


def bounded_property_rows(rows):
    """Ignore oversized or non-scalar properties without truncating their claims."""
    if len(rows) > MAX_PROPERTIES:
        return []
    return [
        row
        for row in rows
        if 0 < len(row["label"]) <= 160
        and len(json.dumps(row["value"], ensure_ascii=False)) <= 1000
    ]


def selected_entity(brand, model, title, rows):
    """Resolve exact labeled brand/model claims without guessing from title or SKU."""
    values = {
        field: [(value, f"schema.product.{field}")] if value else []
        for field, value in (("brand", brand), ("model", model))
    }
    labels = {
        "brand": {"brand", "برند", "نام برند"},
        "model": {"model", "model number", "مدل", "مدل محصول", "شماره مدل"},
    }
    for row in rows:
        for field, aliases in labels.items():
            value = row["value"]
            if _label(row["label"]) in aliases and type(value) in {str, int} and str(value).strip():
                values[field].append((str(value).strip(), row["source"]))
    result = {"brand": "", "model": "", "title": title, "source": "schema.product"}
    for field, candidates in values.items():
        normalize = normalize_brand if field == "brand" else normalize_text
        if candidates and len({normalize(candidate) for candidate, _ in candidates}) == 1:
            result[field] = candidates[0][0]
            result[field + "_source"] = candidates[0][1]
        elif candidates:
            result["unresolved_options"] = True
    return result
