import datetime
import re
import urllib.parse
from playwright.sync_api import sync_playwright

KEYWORD = "モバイルバッテリー 大容量"
MIN_PRICE = 2000
MAX_ITEMS = 15
AFFILIATE_ID = "5a3cab64.ac73a3a7.5a3cab65.30f4e605"

def fetch_rakuten_items():
    items = []
    search_url = f"https://search.rakuten.co.jp/search/mall/{KEYWORD}/?s=2&min={MIN_PRICE}"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        )
        page = context.new_page()
        page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3000)

        cards = page.locator(".searchresultitem").all()
        print(f"画面上の商品カード数: {len(cards)}件")

        for card in cards:
            if len(items) >= MAX_ITEMS:
                break
            try:
                # 1. 商品リンク（item.rakuten.co.jp を含むaタグ）を探す
                link_el = card.locator("a[href*='item.rakuten.co.jp']").first
                if link_el.count() == 0:
                    continue

                raw_url = link_el.get_attribute("href")
                name = link_el.get_attribute("title") or link_el.inner_text(timeout=1000).strip()
                if not name:
                    name = card.locator("h2").first.inner_text(timeout=1000).strip()

                # 2. カード全体のテキストから「〇〇円」の金額を直接抜き出す（クラス名に依存しない）
                card_text = card.inner_text(timeout=1000)
                price_matches = re.findall(r"([\d,]+)\s*円", card_text)
                if not price_matches:
                    continue

                # 抜き出した金額から最低価格以上の最初の金額を採用
                price = 0
                for p_str in price_matches:
                    val = int(p_str.replace(",", ""))
                    if val >= MIN_PRICE:
                        price = val
                        break
                if price == 0:
                    continue

                if AFFILIATE_ID and raw_url:
                    encoded_url = urllib.parse.quote(raw_url, safe="")
                    aff_url = f"https://hb.afl.rakuten.co.jp/hgc/{AFFILIATE_ID}/?pc={encoded_url}"
                else:
                    aff_url = raw_url

                items.append({
                    "name": name,
                    "price": price,
                    "url": aff_url
                })
            except Exception:
                continue

        browser.close()
    return items

def build_html(items):
    sorted_items = sorted(items, key=lambda x: x["price"])
    today = datetime.date.today().strftime("%Y年%m月%d日")

    rows_html = ""
    for rank, item in enumerate(sorted_items, start=1):
        rows_html += f"""
        <tr>
          <td><strong>{rank}位</strong></td>
          <td>{item['name']}</td>
          <td class="price">{item['price']:,}円</td>
          <td><a href="{item['url']}" target="_blank" rel="nofollow sponsored" class="btn">楽天市場で見る</a></td>
        </tr>
        """

    html_content = f"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>【{today}最新】{KEYWORD} 最安値比較ランキング</title>
  <style>
    body {{ font-family: "Hiragino Kaku Gothic ProN", "Meiryo", sans-serif; max-width: 960px; margin: 40px auto; padding: 0 20px; color: #333; }}
    h1 {{ font-size: 24px; border-bottom: 3px solid #bf0000; padding-bottom: 10px; }}
    .updated {{ color: #666; font-size: 14px; margin-bottom: 24px; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 20px; }}
    th, td {{ border: 1px solid #ddd; padding: 12px; text-align: left; }}
    th {{ background-color: #f8fafc; }}
    .price {{ font-weight: bold; color: #bf0000; white-space: nowrap; }}
    .btn {{ display: inline-block; background: #bf0000; color: #fff; padding: 8px 14px; text-decoration: none; border-radius: 6px; font-size: 14px; white-space: nowrap; }}
    .btn:hover {{ background: #990000; }}
  </style>
</head>
<body>
  <h1>【{today}最新】{KEYWORD} 最安値比較ランキング</h1>
  <p class="updated">最終自動更新日：{today}（{MIN_PRICE:,}円以上の商品を価格の安い順に自動集計）</p>
  <table>
    <thead>
      <tr><th>順位</th><th>商品名</th><th>現在価格</th><th>購入・詳細</th></tr>
    </thead>
    <tbody>
      {rows_html}
    </tbody>
  </table>
</body>
</html>
"""
    with open("index.html", "w", encoding="utf-8") as f:
        f.write(html_content)

if __name__ == "__main__":
    print("楽天市場から最新価格を取得中...")
    rakuten_items = fetch_rakuten_items()
    print(f"{len(rakuten_items)}件の商品を取得しました。")
    build_html(rakuten_items)
    print("完了：index.html を生成しました！")
