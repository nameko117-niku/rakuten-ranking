import datetime
import html
import urllib.parse
from playwright.sync_api import sync_playwright

# ==========================================
# アフィリエイト設定（あなたのIDを設定済み）
# ==========================================
RAKUTEN_AFFILIATE_ID = "5a3cab64.ac73a3a7.5a3cab65.30f4e605"

# もしもアフィリエイトのAmazon用 a_id（例: "1234567"）。空欄の場合は通常のAmazon検索リンクになります
MOSHIMO_AMAZON_AID = ""

# ==========================================
# 自動取得するジャンル一覧（自由に追加・変更可能）
# ==========================================
CATEGORIES = [
    {"id": "battery", "name": "🔋 モバイルバッテリー", "keyword": "モバイルバッテリー"},
    {"id": "earphone", "name": "🎧 ワイヤレスイヤホン", "keyword": "ワイヤレスイヤホン"},
    {"id": "disaster", "name": "🎒 防災グッズ", "keyword": "防災セット"},
    {"id": "furusato", "name": "🥩 ふるさと納税", "keyword": "ふるさと納税 人気"},
    {"id": "protein", "name": "💪 プロテイン", "keyword": "プロテイン"},
]

def build_rakuten_link(item_url):
    if not RAKUTEN_AFFILIATE_ID:
        return item_url
    encoded_url = urllib.parse.quote(item_url, safe="")
    return f"https://hb.afl.rakuten.co.jp/ichiba/{RAKUTEN_AFFILIATE_ID}/?pc={encoded_url}"

def build_amazon_link(item_title):
    # 商品名の先頭30文字でAmazon検索URLを生成
    clean_query = item_title[:30].strip()
    amazon_search_url = f"https://www.amazon.co.jp/s?k={urllib.parse.quote(clean_query)}"
    if not MOSHIMO_AMAZON_AID:
        return amazon_search_url
    encoded_amazon = urllib.parse.quote(amazon_search_url, safe="")
    return f"//af.moshimo.com/af/c/click?a_id={MOSHIMO_AMAZON_AID}&p_id=170&pc_id=185&pl_id=4062&url={encoded_amazon}"

def scrape_rakuten_keyword(page, keyword, limit=15):
    url = f"https://search.rakuten.co.jp/search/mall/{urllib.parse.quote(keyword)}/"
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3000)

    items = []
    cards = page.locator(".searchresultitem").all()
    for card in cards:
        if len(items) >= limit:
            break
        try:
            title_el = card.locator("h2 a").first
            if title_el.count() == 0:
                continue
            title = title_el.inner_text().strip()
            href = title_el.get_attribute("href") or ""
            if not title or not href.startswith("http"):
                continue

            price_el = card.locator(".price--OX_YW, [class*='price']").first
            price_text = price_el.inner_text().strip() if price_el.count() > 0 else "価格要確認"
            price_line = price_text.splitlines()[0] if price_text else "価格要確認"

            img_el = card.locator("img").first
            img_src = img_el.get_attribute("src") if img_el.count() > 0 else ""

            items.append({
                "rank": len(items) + 1,
                "title": title,
                "price": price_line,
                "img": img_src,
                "rakuten_url": build_rakuten_link(href),
                "amazon_url": build_amazon_link(title),
            })
        except Exception:
            continue
    return items

def generate_html(all_data):
    now_jst = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)).strftime("%Y/%m/%d %H:%M")

    tabs_html = ""
    sections_html = ""

    for idx, cat in enumerate(CATEGORIES):
        active_class = "active" if idx == 0 else ""
        display_style = "block" if idx == 0 else "none"
        tabs_html += f'<button class="tab-btn {active_class}" onclick="switchTab(\'{cat["id"]}\', this)">{html.escape(cat["name"])}</button>\n'

        items = all_data.get(cat["id"], [])
        cards_html = ""
        for item in items:
            safe_title = html.escape(item["title"])
            safe_price = html.escape(item["price"])
            img_tag = f'<img src="{html.escape(item["img"])}" alt="{safe_title}" loading="lazy">' if item["img"] else '<div class="no-img">No Image</div>'

            cards_html += f"""
            <div class="item-card">
                <div class="rank-badge rank-{item['rank']}">{item['rank']}位</div>
                <div class="item-img">{img_tag}</div>
                <div class="item-info">
                    <h3 class="item-title">{safe_title}</h3>
                    <div class="item-price">{safe_price}</div>
                    <div class="btn-group">
                        <a href="{html.escape(item['rakuten_url'])}" target="_blank" rel="nofollow sponsored noopener" class="btn btn-rakuten">楽天市場で見る</a>
                        <a href="{html.escape(item['amazon_url'])}" target="_blank" rel="nofollow sponsored noopener" class="btn btn-amazon">Amazonで価格を見る</a>
                    </div>
                </div>
            </div>
            """

        if not cards_html:
            cards_html = '<p class="empty-msg">現在データを取得中です。次回の自動更新をお待ちください。</p>'

        sections_html += f"""
        <section id="sec-{cat['id']}" class="category-section" style="display: {display_style};">
            <h2 class="section-title">{html.escape(cat['name'])} 人気ランキング TOP{len(items)}</h2>
            <div class="item-list">
                {cards_html}
            </div>
        </section>
        """

    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>人気商品 最安値・ランキング比較ナビ（毎日自動更新）</title>
    <style>
        :root {{
            --rakuten: #bf0000;
            --amazon: #ff9900;
            --bg: #f4f6f9;
            --card: #ffffff;
            --text: #222222;
        }}
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Hiragino Sans", sans-serif; background: var(--bg); color: var(--text); line-height: 1.5; }}
        header {{ background: #1e293b; color: #fff; padding: 20px 16px; text-align: center; }}
        header h1 {{ font-size: 1.4rem; margin-bottom: 6px; }}
        .update-time {{ font-size: 0.85rem; color: #cbd5e1; }}
        .tab-bar {{ display: flex; flex-wrap: wrap; justify-content: center; gap: 8px; padding: 14px 12px; background: #fff; border-bottom: 1px solid #e2e8f0; position: sticky; top: 0; z-index: 100; }}
        .tab-btn {{ padding: 8px 14px; border: 1px solid #cbd5e1; border-radius: 999px; background: #f8fafc; color: #334155; font-size: 0.9rem; font-weight: bold; cursor: pointer; transition: 0.2s; }}
        .tab-btn:hover {{ background: #e2e8f0; }}
        .tab-btn.active {{ background: #1e293b; color: #fff; border-color: #1e293b; }}
        main {{ max-width: 900px; margin: 20px auto; padding: 0 12px; }}
        .section-title {{ font-size: 1.2rem; margin-bottom: 16px; padding-left: 10px; border-left: 4px solid var(--rakuten); }}
        .item-list {{ display: flex; flex-direction: column; gap: 14px; }}
        .item-card {{ display: flex; align-items: center; gap: 16px; background: var(--card); border-radius: 10px; padding: 14px; box-shadow: 0 2px 6px rgba(0,0,0,0.06); position: relative; }}
        .rank-badge {{ position: absolute; top: 0; left: 0; background: #475569; color: #fff; font-size: 0.8rem; font-weight: bold; padding: 3px 10px; border-radius: 10px 0 8px 0; }}
        .rank-1 {{ background: #d97706; }}
        .rank-2 {{ background: #64748b; }}
        .rank-3 {{ background: #b45309; }}
        .item-img {{ width: 110px; height: 110px; flex-shrink: 0; display: flex; align-items: center; justify-content: center; margin-top: 10px; }}
        .item-img img {{ max-width: 100%; max-height: 100%; object-fit: contain; border-radius: 6px; }}
        .item-info {{ flex: 1; min-width: 0; }}
        .item-title {{ font-size: 0.98rem; font-weight: 600; margin-bottom: 8px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }}
        .item-price {{ font-size: 1.25rem; font-weight: bold; color: var(--rakuten); margin-bottom: 10px; }}
        .btn-group {{ display: flex; flex-wrap: wrap; gap: 8px; }}
        .btn {{ flex: 1; min-width: 150px; text-align: center; padding: 10px 12px; border-radius: 6px; text-decoration: none; font-weight: bold; font-size: 0.9rem; transition: opacity 0.2s; }}
        .btn:hover {{ opacity: 0.88; }}
        .btn-rakuten {{ background: var(--rakuten); color: #fff; }}
        .btn-amazon {{ background: var(--amazon); color: #111; }}
        footer {{ text-align: center; padding: 24px 12px; font-size: 0.8rem; color: #64748b; }}
        @media (max-width: 600px) {{
            .item-card {{ flex-direction: column; align-items: stretch; }}
            .item-img {{ width: 140px; height: 140px; margin: 14px auto 0; }}
            .btn-group {{ flex-direction: column; }}
        }}
    </style>
</head>
<body>
    <header>
        <h1>人気商品 楽天・Amazon価格比較ランキング</h1>
        <div class="update-time">最終自動更新: {now_jst}（毎日朝7:00更新）</div>
    </header>
    <nav class="tab-bar">
        {tabs_html}
    </nav>
    <main>
        {sections_html}
    </main>
    <footer>
        <p>※本サイトはアフィリエイトプログラムに参加しています。価格や在庫は変動する場合がありますので各ショップにてご確認ください。</p>
    </footer>
    <script>
        function switchTab(catId, btn) {{
            document.querySelectorAll('.category-section').forEach(el => el.style.display = 'none');
            document.getElementById('sec-' + catId).style.display = 'block';
            document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
        }}
    </script>
</body>
</html>
"""

def main():
    all_data = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            locale="ja-JP"
        )
        page = context.new_page()
        for cat in CATEGORIES:
            print(f"Scraping: {cat['name']} ({cat['keyword']})")
            all_data[cat["id"]] = scrape_rakuten_keyword(page, cat["keyword"], limit=15)
        browser.close()

    html_content = generate_html(all_data)
    with open("index.html", "w", encoding="utf-8") as f:
        f.write(html_content)
    print("Successfully generated multi-category index.html")

if __name__ == "__main__":
    main()