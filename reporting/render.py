#!/usr/bin/env python3
"""日次チェック報告の HTML 生成（JSON → HTML）。

エージェントは構造化データ（JSON）を書くだけで、HTML の組み立ては
このスクリプトが行う（トークン消費を抑えるため）。

使い方:
    render.py DATA.json OUT.html

実行:
    ~/workspace/tools/report-venv/bin/python ~/workspace/reporting/render.py ...

データ形式:
  予約チェック (type: "shop_b"):
    {"type": "shop_b", "date": "2026-11-08", "title": "...",
     "sections": [{"heading": "新規予約", "items": [
        {"brand": "BRAND_1", "name": "...", "url": "https://...",
         "image_url": "https://... (直リンク。無ければ null)",
         "price": 3564, "list_price": 3960, "release": "2026年3月",
         "status": "予約受付中", "note": "...",
         "stores": [{"store": "SHOP_B", "url": "https://...",
                      "price": 3564}]}]}]}
    stores（2026-11-29追加）: 予約受付中を確認できた店（新発売は発売を
    確認した店）ごとの店舗名・商品ページURL・税込価格（無ければ null）。
    店舗名は正式な表示名で書く（ホストからの推定はしない）。
  特価チェック (type: "bargain"):
    {"type": "bargain", "date": "2026-11-08", "title": "...",
     "products": [
        {"brand": "トミーテック", "name": "...", "list_price": 4620,
         "image_url": "https://... (代表画像の直リンク。無ければ null)",
         "offers": [
            {"store": "SHOP_D", "url": "https://...", "price": 1980,
             "shipping": 630, "stock": "在庫あり", "note": "..."}]}]}
    offers の total（送料込み総額）と discount_pct（総額ベースの割引率）は
    未指定ならスクリプトが計算する。
  リンク一覧 (type: "links"。PlatformA／PlatformD／X／PlatformE 等の紹介報告用。
  画像は使わない):
    {"type": "links", "date": "2026-11-08", "title": "...",
     "sections": [{"heading": "紹介", "items": [
        {"name": "r/example", "url": "https://...",
         "meta": "約280万人", "note": "対象外の理由など（任意）",
         "links": [{"label": "動画1", "url": "https://..."}]}]}]}
    links は任意の追加リンク（X の動画直リンク、PlatformE のプロフィール等）。
"""
import json
import os
import re
import sys

from jinja2 import Environment, FileSystemLoader, select_autoescape

HERE = os.path.dirname(os.path.abspath(__file__))


def brand_key(b):
    return b or ""


def release_key(s):
    """発売日文字列を並び替えキーにする。

    「2026年3月」「2026年11月中旬」「2026年12月以降」「2026年11月21日」等を
    (年, 月, 日相当) に変換する。上旬=1日、中旬=11日、下旬=21日、
    「以降」はその月の確定した日程より後（32日相当）、表記なし・不明は最後。
    """
    if not s:
        return (9999, 99, 99)
    m = re.search(r"(\d{4})年\s*(\d{1,2})月", s)
    if not m:
        return (9998, 99, 99)
    y, mo = int(m.group(1)), int(m.group(2))
    rest = s[m.end():]
    d = re.search(r"(\d{1,2})日", rest)
    if d:
        day = int(d.group(1))
    elif "上旬" in rest:
        day = 1
    elif "中旬" in rest:
        day = 11
    elif "下旬" in rest:
        day = 21
    elif "以降" in rest:
        day = 32
    else:
        day = 1
    return (y, mo, day)


def group_by_brand(items):
    """ブランド昇順に並んだ items を、ブランドごとのグループに分ける。"""
    groups = []
    for it in items:
        b = it.get("brand") or "その他"
        if groups and groups[-1]["brand"] == b:
            groups[-1]["items"].append(it)
        else:
            groups.append({"brand": b, "items": [it]})
    return groups


def sort_shop_b(data):
    """予約レポート: セクション内を ブランド昇順→発売日昇順→価格昇順 に並べる。"""
    for s in data.get("sections", []):
        s["items"] = sorted(
            s.get("items", []),
            key=lambda it: (
                brand_key(it.get("brand")),
                release_key(it.get("release")),
                it.get("price") if it.get("price") is not None else float("inf"),
            ),
        )
        s["brand_groups"] = group_by_brand(s["items"])
    return data


def yen(v):
    if v is None:
        return ""
    return f"¥{v:,}"


def enrich_bargain(data):
    for p in data.get("products", []):
        lp = p.get("list_price")
        for o in p.get("offers", []):
            if o.get("total") is None and o.get("price") is not None:
                o["total"] = o["price"] + (o.get("shipping") or 0)
            if o.get("discount_pct") is None and lp and o.get("total") is not None:
                o["discount_pct"] = round((1 - o["total"] / lp) * 100, 1)
        o_list = p.get("offers", [])
        o_list.sort(key=lambda o: (o.get("total") is None, o.get("total") or 0))
        p["offers"] = o_list
    # 特価レポート: 商品を ブランド昇順→価格昇順（最安オファーの商品価格）に並べる
    def product_key(p):
        prices = [o.get("price") for o in p.get("offers", []) if o.get("price") is not None]
        return (brand_key(p.get("brand")), min(prices) if prices else float("inf"))

    data["products"] = sorted(data.get("products", []), key=product_key)
    data["brand_groups"] = group_by_brand(data["products"])
    return data


def main():
    if len(sys.argv) != 3:
        print("usage: render.py DATA.json OUT.html", file=sys.stderr)
        return 2
    with open(sys.argv[1], encoding="utf-8") as f:
        data = json.load(f)
    rtype = data.get("type")
    if rtype not in ("shop_b", "bargain", "links"):
        print(f"unknown type: {rtype}", file=sys.stderr)
        return 2
    if rtype == "bargain":
        data = enrich_bargain(data)
    if rtype == "shop_b":
        data = sort_shop_b(data)
    env = Environment(
        loader=FileSystemLoader(os.path.join(HERE, "templates")),
        autoescape=select_autoescape(["html"]),
    )
    env.filters["yen"] = yen
    tpl = env.get_template(f"{rtype}.html.j2")
    html = tpl.render(**data)
    with open(sys.argv[2], "w", encoding="utf-8") as f:
        f.write(html)
    print(f"wrote {sys.argv[2]} ({len(html)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
