"""Normalize explicit specification claims without filling gaps or discarding conflicts."""

import re
from copy import deepcopy

from bs4 import BeautifulSoup

from catalog.profiles import NUMERIC, PROFILES, UNKNOWN, normalize_attributes, normalize_text


def _text(value):
    if value is None:
        return ""
    return normalize_text(
        BeautifulSoup(str(value), "html.parser").get_text(" ", strip=True).replace("\\n", " ")
    )


def _observations(properties):
    if isinstance(properties, dict):
        return [
            {"source": "properties", "label": label, "raw": deepcopy(value)}
            for label, value in properties.items()
        ]
    if not isinstance(properties, list):
        raise ValueError("Properties must be an object or a list of observations")
    observations = []
    for item in properties:
        if not isinstance(item, dict) or "label" not in item or "value" not in item:
            raise ValueError("Each property observation must contain label and value")
        observations.append(
            {
                "source": deepcopy(item.get("source", "properties")),
                "label": deepcopy(item["label"]),
                "raw": deepcopy(item["value"]),
            }
        )
    return observations


def extract_property_attributes(category, properties, labels):
    """Return accepted attributes and per-field evidence for the requested labels.

    Mapping input accepts ``label -> raw value``. List input preserves repeated
    labels using ``{label, value, source}`` observations. Canonical keys in the
    supplied labels mapping are accepted as labels too. Values are normalized as
    complete scalars: a numeric prefix is never enough to establish a fact.

    Unknown observations do not establish or contradict a fact. Unparseable
    claims are ambiguous; different accepted claims conflict. Neither can supply
    an attribute, and disputed identity fields also receive a quarantine marker.
    """
    if category not in PROFILES:
        raise ValueError("Unknown category")
    observations = [(_text(item["label"]), item) for item in _observations(properties)]
    attributes = {}
    evidence = {}
    conflicts = []
    for key, aliases in labels.items():
        accepted_labels = {_text(key), *(_text(alias) for alias in aliases)}
        matched = [
            deepcopy(observation)
            for label, observation in observations
            if any(
                label == alias or label.startswith(alias + " (")
                for alias in accepted_labels
                if alias
            )
        ]
        values = []
        invalid = False
        for observation in matched:
            raw = observation["raw"]
            text = _text(raw)
            if text in UNKNOWN or text in {"-", "—", "–"}:
                continue
            if isinstance(raw, (dict, list, tuple, set)):
                invalid = True
                continue
            # This is a spelling normalization, not a unit or value inference.
            text = re.sub(r"مگا\s*بایت", "mb", text)
            # Canonical keys encode a unit. Retailer labels generally do not:
            # e.g. an unlabelled capacity of 4 could be MB or GB.
            if key in NUMERIC - {"pack_count"} and re.fullmatch(r"\d+(?:[.٫]\d+)?", text):
                label = _text(observation["label"])
                if label != key:
                    unit = re.search(r"\(([^()]+)\)$", label)
                    if not unit:
                        invalid = True
                        continue
                    text = f"{text} {unit[1]}"
            try:
                normalized = normalize_attributes(category, {key: text})
            except (TypeError, ValueError):
                invalid = True
                continue
            if key not in normalized:
                continue
            value = normalized[key]
            observation["normalized"] = value
            if value not in values:
                values.append(value)
        if len(values) > 1:
            status = "conflict"
        elif invalid:
            status = "ambiguous"
        elif values:
            status = "observed"
        else:
            status = "missing"
        field = {"status": status, "observations": matched}
        if status == "observed":
            field["value"] = values[0]
            attributes[key] = values[0]
        elif status in {"conflict", "ambiguous"} and key in PROFILES[category]["identity"]:
            conflicts.append(key)
        evidence[key] = field
    if conflicts:
        attributes["identity_conflicts"] = sorted(conflicts)
    return attributes, evidence
