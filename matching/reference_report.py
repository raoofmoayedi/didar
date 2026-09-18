"""Portable Persian review packet; every source string is escaped as data."""

import html
import json

from web.url_safety import safe_http_url

STATES = {
    "ready_for_human_review": "آمادهٔ بررسی انسانی؛ تأیید نشده",
    "blocked": "نیازمند شاهد یا رفع تعارض",
    "insufficient_evidence": "شاهد کافی نیست",
    "conflicting_evidence": "شواهد متعارض",
    "hard_conflict": "تعارض طبق قواعد هویت؛ نیازمند بازبینی",
    "candidate": "نامزد مقایسه",
    "conflict_control": "نمونهٔ کنترل تعارض",
}


def _escape(value):
    return html.escape(str(value), quote=True)


def _json(value):
    return _escape(json.dumps(value, ensure_ascii=False, indent=2))


def render_reference_html(report):
    cards = []
    for case in report["cases"]:
        urls = []
        for page in case.get("pages", []):
            url = safe_http_url(page.get("url", ""))
            label = "صفحهٔ " + str(page.get("page_id", page.get("id", "")))
            if url:
                urls.append(
                    f'<a href="{_escape(url)}" target="_blank" rel="noopener noreferrer">{_escape(label)} ↗</a>'
                )
        variants = []
        for variant in case.get("variants", []):
            links = []
            for task in variant.get("tasks", []):
                task_id = task.get("id", task.get("task_id"))
                if isinstance(task_id, int) and not isinstance(task_id, bool) and task_id > 0:
                    links.append(
                        f'<a href="http://127.0.0.1:8000/operations/review/{task_id}/">بررسی {task_id} در برنامهٔ محلی</a>'
                    )
            variant_id = variant.get("variant_id", variant.get("id", ""))
            title = variant.get("title", "")
            variants.append(
                f"<details><summary>نسخهٔ {_escape(variant_id)} · {_escape(title)}</summary>"
                f'<nav>{" · ".join(links)}</nav><pre dir="auto">{_json(variant)}</pre></details>'
            )
        state = case.get("assessment", "blocked")
        cards.append(
            f'<article id="case-{_escape(case["id"])}"><header><h2>{_escape(case["id"])}'
            f" · {_escape(STATES.get(case['kind'], case['kind']))}</h2>"
            f'<span class="status">{_escape(STATES.get(state, state))}</span></header>'
            f"<p>{_escape(case['reason'])}</p><nav>{' · '.join(urls)}</nav>"
            f'<details><summary>موانع و مقایسهٔ هویت</summary><pre dir="auto">{_json({"blockers": case.get("blockers", []), "pairs": case.get("pairs", [])})}</pre></details>'
            f"<p>{len(case.get('variants', []))} نسخهٔ منبع در این پرونده بررسی شده است.</p>"
            f"{''.join(variants)}</article>"
        )
    return f"""<!doctype html>
<html lang="fa" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>پروندهٔ بررسی مجموعهٔ مرجع</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#f5f6f8;color:#202736;font-family:Tahoma,Arial,sans-serif;line-height:1.9}}main{{max-width:1120px;margin:auto;padding:24px}}h1{{font-size:25px}}h2{{font-size:19px;margin:0}}.intro,article{{background:white;border:1px solid #dfe3ea;border-radius:12px;padding:22px;margin-bottom:20px}}header{{display:flex;justify-content:space-between;gap:16px;flex-wrap:wrap}}.status{{background:#fff2d7;color:#704600;border-radius:6px;padding:4px 10px}}a{{color:#a82938;overflow-wrap:anywhere}}nav{{margin:10px 0}}pre{{font-size:13px;white-space:pre-wrap;overflow-wrap:anywhere;background:#f3f5f8;padding:12px;border-radius:6px}}details{{border-top:1px solid #e4e7ec;padding:12px 0}}summary{{cursor:pointer;font-weight:bold}}.notice{{border-right:4px solid #da9a2b;padding:8px 14px;background:#fff8e9}}.muted{{color:#586376;font-size:13px}}@media(max-width:600px){{main{{padding:12px}}.intro,article{{padding:15px}}h1{{font-size:21px}}}}
</style><main><section class="intro"><h1>پروندهٔ بررسی مجموعهٔ مرجع</h1>
<p>{_escape(report.get("label", ""))}</p><p class="muted">زمان تهیه: <bdi>{_escape(report["generated_at"])}</bdi></p>
<p class="notice">این گزارش بررسی ماشینی شواهد است و تأیید انسانی یا برچسب آموزشی محسوب نمی‌شود. مقادیر نامعلوم حفظ شده‌اند؛ اختلاف نام مدل نیز خودکار هم‌ارز فرض نشده است.</p>
<p>برای دیدن متن شاهد و شرایط هر پیشنهاد، جزئیات نسخه را باز کنید. ثبت تصمیم مستند در صفحهٔ بررسی برنامه انجام می‌شود. این فایل وضعیت زمان تهیه را نشان می‌دهد؛ پیش از تصمیم، وضعیت تازه را در برنامه بررسی کنید.</p>
<details><summary>شمارش و محدودهٔ بررسی</summary><pre dir="auto">{_json(report.get("counts", {}))}</pre></details>
<details><summary>محدودیت‌ها</summary><pre dir="auto">{_json(report.get("warnings", []))}</pre></details>
<nav><a href="report.json">دادهٔ کامل گزارش</a> · <a href="plan.json">فهرست انتخاب پرونده‌ها</a> · <a href="checksums.json">شناسهٔ محتوای فایل‌ها</a></nav></section>{"".join(cards)}</main></html>"""
