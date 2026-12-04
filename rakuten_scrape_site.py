"""
楽天・Amazon 価格比較ランキングサイト生成スクリプト v2
=====================================================
GitHub Actions (毎日朝7:00 JST) で実行され、楽天市場から5ジャンルの
人気商品を取得して1ファイルの静的HTML (index.html) を生成する。

v2 の改善点:
  [1] 規約遵守・信頼性
      - ページ最上部にステマ規制対応のPR表記を追加
      - 各商品カードに価格変動の注記 + 画面上部にAPI取得日時(最終更新日時)を表示
      - 楽天APIの商品画像・商品名は一切改変せず、アスペクト比を保って表示
        (画像URLに加工パラメータを付けない / object-fit: contain / タイトルは原文のまま)
  [2] CVRアップ
      - モバイルファースト + 幅広・高さ48px以上のCTAボタン
      - 各カテゴリ上部に1〜3位の比較表(価格帯・レビュー評価・おすすめな人)
      - 楽天イベント(スーパーSALE / お買い物マラソン / 大感謝祭 / 5と0のつく日)を
        自動判定し、該当日はポイントアップバナーを表示 (生成時 + 読み込み時のJS再判定)
  [3] オリジナル価値・SEO
      - 各商品カードに「おすすめな人」「選び方のポイント・注意点」を表示
        (カテゴリ別テンプレート + レビュー点数・件数に応じた自動コメント)
      - カテゴリ別のSEOタイトル / meta description / JSON-LD(構造化データ)を動的生成
      - 取得価格で並べ替え(価格の安い順)してから順位を付ける
        ※ 楽天検索のデフォルト表示順は価格順ではないため、並べ替えが必須

注意:
  - レビュー情報は楽天検索結果ページの表示テキストからベストエフォートで抽出する。
    楽天側のHTML変更で取れなくなった場合は「―」表示になり、自動コメントは
    テンプレートのみにフォールバックする(スクリプトは止まらない)。
  - イベント日程は楽天の公式発表が開催2日前頃に出るため、DATED_EVENTS は
    予測を含む。確定日程が発表されたらここを更新すること。
"""

import datetime
import html
import json
import re
import urllib.parse
from playwright.sync_api import sync_playwright

# ==========================================
# サイト基本設定
# ==========================================
SITE_URL = "https://rakuten-ranking2.satakewater0117.workers.dev/"
SITE_NAME = "人気商品 楽天・Amazon価格比較ランキング"

# アフィリエイト設定（あなたのIDを設定済み）
RAKUTEN_AFFILIATE_ID = "5a3cab64.ac73a3a7.5a3cab65.30f4e605"

# もしもアフィリエイトのAmazon用 a_id（例: "1234567"）。空欄の場合は通常のAmazon検索リンクになります
MOSHIMO_AMAZON_AID = ""

# ==========================================
# 楽天イベント設定
# 公式発表は開催の約2日前に出るため、日程は「確定」と「予測」を分けて管理する。
# 確定日程が出たら DATED_EVENTS に追記/修正するだけでバナーが切り替わる。
# ==========================================
SUPER_SALE_URL = "https://event.rakuten.co.jp/campaign/supersale/"
MARATHON_URL = "https://event.rakuten.co.jp/campaign/point-up/marathon/"

# スーパーSALEは例年、3・6・9・12月の「4日20:00〜11日01:59」開催。
# (2026年12月は公式発表で 12/4 20:00〜12/11 01:59 と確定済み)
SUPER_SALE_MONTHS = (3, 6, 9, 12)
SUPER_SALE_START_DAY, SUPER_SALE_START_HOUR = 4, 20
SUPER_SALE_END_DAY, SUPER_SALE_END_HOUR, SUPER_SALE_END_MIN = 11, 1, 59

# 日付指定のイベント (start/end は (年, 月, 日, 時, 分))
# predicted=True は公式未発表の予測日程 (過去の開催パターンからの推定)。
DATED_EVENTS = [
    {
        "key": "marathon",
        "name": "楽天お買い物マラソン",
        "start": (2027, 1, 9, 20, 0),
        "end": (2027, 1, 16, 1, 59),
        "url": MARATHON_URL,
        "benefit": "ショップ買いまわりでポイント最大10倍",
        "predicted": True,
    },
    {
        "key": "thanksgiving",
        "name": "楽天大感謝祭",
        "start": (2026, 12, 19, 20, 0),
        "end": (2026, 12, 26, 1, 59),
        "url": None,  # 公式会場URLは開催時に確認して設定する
        "benefit": "ショップ買いまわりでポイント最大10倍",
        "predicted": True,
    },
]

# 「5と0のつく日」は毎月5・10・15・20・25・30日(エントリー+楽天カード利用でポイント5倍)
FIVE_ZERO_DAYS = (5, 10, 15, 20, 25, 30)

# バナーを「まもなく開催」として予告表示する猶予(開始の48時間前から)
UPCOMING_HOURS = 48


def _dt(t):
    return datetime.datetime(*t)


def detect_events(now):
    """指定日時(日本時間)に開催中・まもなく開催の楽天イベントを判定する。

    戻り値: (active, upcoming)
      active:   開催中のイベント dict のリスト
      upcoming: 開始まで48時間以内のイベント dict のリスト
    各 dict: {key, name, benefit, url, predicted, start, end, kind}
    kind は "supersale" / "marathon" / "thanksgiving" / "five-zero"。
    """
    # now にはタイムゾーン付き(JST)が渡されることもあるため、比較用に naive JST へ揃える。
    # (イベントの開始・終了日時はタイムゾーンなしで持っているため、そのままだと
    #  aware と naive の比較で TypeError になる)
    now = now.replace(tzinfo=None)
    active, upcoming = [], []

    # --- スーパーSALE (四半期ルール: 3・6・9・12月の4日20:00〜11日01:59) ---
    if now.month in SUPER_SALE_MONTHS:
        start = datetime.datetime(now.year, now.month, SUPER_SALE_START_DAY,
                                  SUPER_SALE_START_HOUR, 0)
        end = datetime.datetime(now.year, now.month, SUPER_SALE_END_DAY,
                                SUPER_SALE_END_HOUR, SUPER_SALE_END_MIN)
        ev = {
            "key": "supersale", "name": "楽天スーパーSALE",
            "benefit": "ショップ買いまわりでポイント最大10倍・上限7,000pt",
            "url": SUPER_SALE_URL, "predicted": False,
            "start": start, "end": end, "kind": "supersale",
        }
        if start <= now <= end:
            active.append(ev)
        elif datetime.timedelta(0) < (start - now) <= datetime.timedelta(hours=UPCOMING_HOURS):
            upcoming.append(ev)

    # --- 日付指定のイベント (マラソン / 大感謝祭) ---
    for ev0 in DATED_EVENTS:
        start, end = _dt(ev0["start"]), _dt(ev0["end"])
        ev = dict(ev0)
        ev["start"], ev["end"] = start, end
        ev["kind"] = ev0["key"]
        if start <= now <= end:
            active.append(ev)
        elif datetime.timedelta(0) < (start - now) <= datetime.timedelta(hours=UPCOMING_HOURS):
            upcoming.append(ev)

    # --- 5と0のつく日 (毎月5・10・15・20・25・30日。終日対象) ---
    if now.day in FIVE_ZERO_DAYS:
        active.append({
            "key": "five-zero", "name": "5と0のつく日",
            "benefit": "エントリー＆楽天カード利用でポイント5倍",
            "url": None, "predicted": False,
            "start": datetime.datetime(now.year, now.month, now.day, 0, 0),
            "end": datetime.datetime(now.year, now.month, now.day, 23, 59),
            "kind": "five-zero",
        })

    # 表示順: スーパーSALE > マラソン > 大感謝祭 > 5と0のつく日
    order = {"supersale": 0, "marathon": 1, "thanksgiving": 2, "five-zero": 3}
    active.sort(key=lambda e: order.get(e["kind"], 9))
    upcoming.sort(key=lambda e: order.get(e["kind"], 9))
    return active, upcoming

# ==========================================
# カテゴリ設定 (SEO文言・ガイド文つき)
# guide の文言はカテゴリ共通の一般的な選び方アドバイスであり、
# 個別商品の仕様を断定するものではない(景表法・薬機法等の誇大表現を避ける)。
# ==========================================
def _cat(cid, name, keyword, seo_title, seo_desc, intro, for_who, points, caution):
    return {
        "id": cid, "name": name, "keyword": keyword,
        "seo_title": seo_title, "seo_desc": seo_desc, "intro": intro,
        "guide": {"for_who": for_who, "points": points, "caution": caution},
    }


CATEGORIES = [
    _cat("battery", "🔋 モバイルバッテリー", "モバイルバッテリー",
         "モバイルバッテリー 最安値ランキング（{ym}最新）｜楽天・Amazon価格比較",
         "{ym}最新のモバイルバッテリー最安値ランキングTOP15。楽天とAmazonの価格を毎日自動更新で比較。容量・急速充電・重さの選び方とレビュー評価付き。",
         "スマホを何度も充電できる大容量モデルから、毎日持ち歩きやすい軽量モデルまで。価格の安い順に並べています。容量と重さのバランス、急速充電への対応を比べるのが選び方のコツです。",
         "外出先でスマホを何度も充電したい人、旅行・出張・防災用に大容量が欲しい人におすすめです。",
         "容量(mAh)と重さのバランス、急速充電(PD・QC)対応、ケーブル内蔵かどうか、PSEマークの有無をチェック。",
         "容量が大きいほど重くなります。毎日持ち歩くなら20,000mAh前後が目安です。"),
    _cat("earphone", "🎧 ワイヤレスイヤホン", "ワイヤレスイヤホン",
         "ワイヤレスイヤホン 最安値ランキング（{ym}最新）｜楽天・Amazon価格比較",
         "{ym}最新のワイヤレスイヤホン最安値ランキングTOP15。楽天とAmazonの価格を毎日自動更新で比較。ノイキャン・連続再生時間・防水性能の選び方とレビュー評価付き。",
         "通勤・通学用から運動用まで、価格の安い順に並べています。ノイズキャンセリングの有無と連続再生時間が満足度を大きく左右します。",
         "通勤・通学で毎日使いたい人、運動中や作業中に使いたい人におすすめです。",
         "ノイズキャンセリングの有無、連続再生時間、防水性能(IPX)、耳へのフィット感をチェック。",
         "音質の好みは個人差が大きいため、レビュー評価と返品・交換条件の確認を。"),
    _cat("disaster", "🎒 防災グッズ", "防災セット",
         "防災グッズ・防災セット 最安値ランキング（{ym}最新）｜楽天・Amazon価格比較",
         "{ym}最新の防災グッズ・防災セット最安値ランキングTOP15。楽天とAmazonの価格を毎日自動更新で比較。セット内容と人数分の備え、選び方のポイント付き。",
         "いざという時の備えを、価格の安い順に並べています。食料・水・衛生用品・ライトなどが人数分そろっているかが選び方のポイントです。",
         "家族で備えたい人、一人暮らしの防災対策を始めたい人におすすめです。",
         "セット内容(食料・水・衛生用品・ライト)、人数分あるか、リュックの容量と重さをチェック。",
         "非常食の賞味期限は定期的なチェックを。期限が近いものからローテーションしましょう。"),
    _cat("furusato", "🥩 ふるさと納税", "ふるさと納税 人気",
         "ふるさと納税 人気返礼品ランキング（{ym}最新）｜楽天・Amazon価格比較",
         "{ym}最新のふるさと納税の人気返礼品ランキングTOP15。楽天の寄付額を毎日自動更新で比較。控除上限の目安と選び方のポイント付き。",
         "人気の返礼品を寄付額の安い順に並べています。寄付前に控除上限額の目安を確認し、ワンストップ特例の対象かどうかもチェックしましょう。",
         "返礼品で食費をまかないたい人、初めてふるさと納税する人におすすめです。",
         "寄付額と返礼品の内容、控除上限額の目安、ワンストップ特例の対象かどうかをチェック。",
         "控除上限を超えると自己負担が増えます。寄付前にシミュレーションを。※ふるさと納税は楽天のポイントアップ施策の対象外です。"),
    _cat("protein", "💪 プロテイン", "プロテイン",
         "プロテイン 最安値ランキング（{ym}最新）｜楽天・Amazon価格比較",
         "{ym}最新のプロテイン最安値ランキングTOP15。楽天とAmazonの価格を毎日自動更新で比較。1食あたりのたんぱく質量と味・溶けやすさの選び方付き。",
         "筋トレ用からダイエット用まで、価格の安い順に並べています。1kgあたりの価格と、1食あたりのたんぱく質量を比べるのがコツです。",
         "筋トレを始めた人、置き換えダイエットをしたい人、毎日続けやすい味を探している人におすすめです。",
         "1食あたりのたんぱく質量、味・溶けやすさ、1kgあたりの価格をチェック。",
         "味の好みが分かれるため、初めての銘柄は少量パックから試すのも手です。"),
]

# ==========================================
# 価格・レビューの解析
# ==========================================
PRICE_NOTE = "※価格やポイント倍率は変動します。最新情報はリンク先でご確認ください"
PR_NOTICE = "※当サイトはアフィリエイト広告（楽天アフィリエイト）を利用しています"


def parse_price_value(price_text):
    """「2,008円」→ 2008。数値が取れなければ None。"""
    if not price_text:
        return None
    digits = re.sub(r"[^\d]", "", price_text.split("円")[0])
    try:
        return int(digits) if digits else None
    except ValueError:
        return None


def parse_review(card_text):
    """カード全体の表示テキストからレビュー平均点と件数をベストエフォートで抽出する。

    楽天検索結果には「4.50（1,234件）」のような表示が出ることが多い。
    取れなければ (None, None) を返し、表示は「―」・コメントはテンプレートのみになる。
    """
    if not card_text:
        return None, None
    text = re.sub(r"\s+", " ", card_text)
    m = re.search(r"(\d\.\d{1,2})\s*[（(]\s*([\d,]+)\s*件", text)
    if m:
        try:
            return float(m.group(1)), int(m.group(2).replace(",", ""))
        except ValueError:
            pass
    m = re.search(r"レビュー\s*(\d\.\d{1,2})", text)
    if m:
        try:
            return float(m.group(1)), None
        except ValueError:
            pass
    m = re.search(r"([\d,]+)\s*件のレビュー", text)
    if m:
        try:
            return None, int(m.group(1).replace(",", ""))
        except ValueError:
            pass
    return None, None


def format_price_yen(value):
    return f"{value:,}円" if value is not None else "―"


def sort_by_price(items):
    """価格の安い順に並べ替え、順位を振り直す。価格不明は末尾へ。"""
    ordered = sorted(items, key=lambda it: (it.get("price_value") is None,
                                            it.get("price_value") or 0))
    for i, it in enumerate(ordered, start=1):
        it["rank"] = i
    return ordered


def auto_comment(item, cat):
    """レビュー点数・件数と順位から自動コメント文を生成する。

    使うのは取得済みの事実(順位・価格・レビュー平均・レビュー件数)のみ。
    商品固有の仕様は断定しない。返り値は文のリスト(最大2文)。
    """
    sentences = []
    score = item.get("review_score")
    count = item.get("review_count")

    if item.get("rank") == 1 and item.get("price_value") is not None:
        sentences.append("このジャンルで最安値の1位です。まず価格重視ならここからチェック。")

    if score is not None and count is not None:
        if score >= 4.5 and count >= 100:
            sentences.append(
                f"レビュー平均★{score}（{count:,}件）と評価が高く、多くの人に選ばれています。")
        elif score >= 4.0:
            sentences.append(f"レビュー平均★{score}（{count:,}件）で評価は安定しています。")
        else:
            sentences.append(
                f"レビュー平均★{score}（{count:,}件）です。購入前にレビュー内容の確認を。")
    elif score is not None:
        sentences.append(f"レビュー平均★{score}です。購入前にレビュー内容の確認を。")
    elif count is not None and count >= 1000:
        sentences.append(f"レビュー件数が{count:,}件超と、多くの人に選ばれています。")

    return sentences[:2]


def short_comment(item, cat):
    """比較表用の短い一言。自動コメントの1文目、なければカテゴリのテンプレート冒頭。"""
    sentences = auto_comment(item, cat)
    if sentences:
        return sentences[0]
    return cat["guide"]["for_who"].split("。")[0] + "。"

# ==========================================
# リンク生成
# ==========================================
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


# ==========================================
# スクレイピング
# ==========================================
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
            # 商品名は楽天の表示原文のまま使う(改変しない)。HTMLエスケープのみ行う。
            title = title_el.inner_text().strip()
            href = title_el.get_attribute("href") or ""
            if not title or not href.startswith("http"):
                continue

            price_el = card.locator(".price--OX_YW, [class*='price']").first
            price_text = price_el.inner_text().strip() if price_el.count() > 0 else "価格要確認"
            price_line = price_text.splitlines()[0] if price_text else "価格要確認"

            # 商品画像URLは楽天の原文のまま使う(リサイズ等の加工パラメータを付けない)。
            img_el = card.locator("img").first
            img_src = img_el.get_attribute("src") if img_el.count() > 0 else ""

            # レビュー情報はカード全体の表示テキストからベストエフォートで抽出
            try:
                card_text = card.inner_text()
            except Exception:
                card_text = ""
            review_score, review_count = parse_review(card_text)

            items.append({
                "rank": len(items) + 1,
                "title": title,
                "price": price_line,
                "price_value": parse_price_value(price_line),
                "review_score": review_score,
                "review_count": review_count,
                "img": img_src,
                "url": href,  # 商品ページの素のURL(JSON-LD用)
                "rakuten_url": build_rakuten_link(href),
                "amazon_url": build_amazon_link(title),
            })
        except Exception:
            continue
    return items

# ==========================================
# イベントバナー HTML
# ==========================================
def _event_period_str(ev):
    start, end = ev["start"], ev["end"]
    if start.date() == end.date():
        return f"{start.month}/{start.day} {start.strftime('%H:%M')}〜{end.strftime('%H:%M')}"
    return (f"{start.month}/{start.day} {start.strftime('%H:%M')}〜"
            f"{end.month}/{end.day} {end.strftime('%H:%M')}")


def event_banner_html(ev, upcoming=False):
    kind = ev["kind"]
    pred = " <span class=\"event-pred\">開催予測</span>" if ev.get("predicted") else ""
    period = _event_period_str(ev)
    if upcoming:
        title = (f"まもなく開催！ {html.escape(ev['name'])}{pred} "
                 f"（{period}〜）")
        sub = "開始したら上のボタンからエントリーをお忘れなく。"
    else:
        title = (f"{html.escape(ev['name'])}開催中！{pred} "
                 f"（{period}）")
        sub = f"{html.escape(ev['benefit'])} ※エントリーが必要です。"
    link = ""
    if ev.get("url"):
        link = (f" <a href=\"{html.escape(ev['url'])}\" target=\"_blank\" "
                f"rel=\"noopener\">公式ページでエントリーする</a>")
    foot = ""
    if kind in ("supersale", "marathon", "thanksgiving"):
        foot = "<div class=\"event-sub\">※ふるさと納税はポイント付与の対象外です。条件は公式ページでご確認ください。</div>"
    cls = "event-banner" + (" event-upcoming" if upcoming else f" event-{kind}")
    # 予告バナーと開催中バナーで data-event を分ける(JSの重複防止・差し替え用)
    data_key = f"{ev['key']}-upcoming" if upcoming else ev["key"]
    return f"""
    <div class="{cls}" data-event="{html.escape(data_key)}">
        <div class="event-title">{title}</div>
        <div class="event-sub">{sub}{link}</div>
        {foot}
    </div>"""


def events_json_for_js(active, upcoming):
    """JSによる読み込み時再判定用のイベントデータ(ISO時刻つき)。"""
    def ser(ev):
        return {
            "key": ev["key"], "name": ev["name"], "benefit": ev["benefit"],
            "url": ev.get("url"), "predicted": bool(ev.get("predicted")),
            "kind": ev["kind"],
            # ISO文字列に +09:00 を付けて日本時間であることを明示(JS側の判定用)
            "start": ev["start"].isoformat() + "+09:00",
            "end": ev["end"].isoformat() + "+09:00",
        }
    return {"active": [ser(e) for e in active],
            "upcoming": [ser(e) for e in upcoming]}

# ==========================================
# 比較表 HTML (各カテゴリの1〜3位)
# ==========================================
def comparison_table_html(cat, items):
    top = items[:3]
    if len(top) < 2:
        return ""
    prices = [it["price_value"] for it in top if it.get("price_value") is not None]
    range_line = ""
    if prices:
        range_line = (f"<p class=\"compare-range\">1〜3位の価格帯："
                      f"{format_price_yen(min(prices))}〜{format_price_yen(max(prices))}</p>")

    def review_cell(it):
        score, count = it.get("review_score"), it.get("review_count")
        if score is not None and count is not None:
            return f"★{score}（{count:,}件）"
        if score is not None:
            return f"★{score}"
        if count is not None:
            return f"{count:,}件"
        return "―"

    def short_title(title, n=26):
        return title if len(title) <= n else title[:n] + "…"

    header_cells = "".join(
        f"<th>{it['rank']}位</th>" for it in top)
    name_cells = "".join(
        f"<td>{html.escape(short_title(it['title']))}</td>" for it in top)
    price_cells = "".join(
        f"<td class=\"compare-price\">{html.escape(it['price'])}</td>" for it in top)
    review_cells = "".join(
        f"<td>{html.escape(review_cell(it))}</td>" for it in top)
    reco_cells = "".join(
        f"<td>{html.escape(short_comment(it, cat))}</td>" for it in top)

    return f"""
    <div class="compare-block">
        <h3 class="compare-title">1〜3位を比較</h3>
        {range_line}
        <div class="compare-wrap">
            <table class="compare-table">
                <thead><tr><th>項目</th>{header_cells}</tr></thead>
                <tbody>
                    <tr><th>商品</th>{name_cells}</tr>
                    <tr><th>価格</th>{price_cells}</tr>
                    <tr><th>レビュー評価</th>{review_cells}</tr>
                    <tr><th>おすすめな人</th>{reco_cells}</tr>
                </tbody>
            </table>
        </div>
    </div>"""


# ==========================================
# 構造化データ (JSON-LD)
# ==========================================
def build_json_ld(all_data, now_str):
    graph = [{
        "@type": "WebSite",
        "name": SITE_NAME,
        "url": SITE_URL,
        "inLanguage": "ja",
        "description": "楽天市場とAmazonの価格を毎日自動更新で比較するランキングサイト。",
    }]
    for cat in CATEGORIES:
        items = all_data.get(cat["id"], [])
        elements = []
        for it in items:
            product = {
                "@type": "Product",
                "name": it["title"],
                "url": it.get("url") or it["rakuten_url"],
            }
            if it.get("img"):
                product["image"] = it["img"]
            if it.get("price_value") is not None:
                product["offers"] = {
                    "@type": "Offer",
                    "price": it["price_value"],
                    "priceCurrency": "JPY",
                    "availability": "https://schema.org/InStock",
                }
            if it.get("review_score") is not None:
                rating = {"@type": "AggregateRating",
                          "ratingValue": it["review_score"]}
                if it.get("review_count") is not None:
                    rating["reviewCount"] = it["review_count"]
                product["aggregateRating"] = rating
            elements.append({
                "@type": "ListItem",
                "position": it["rank"],
                "item": product,
            })
        graph.append({
            "@type": "ItemList",
            "name": f"{cat['name']} 人気ランキング",
            "itemListElement": elements,
        })
    return {
        "@context": "https://schema.org",
        "@graph": graph,
        "dateModified": now_str,
    }

# ==========================================
# HTML生成
# ==========================================
def generate_html(all_data, now=None):
    now = now or (datetime.datetime.now(datetime.timezone.utc)
                  + datetime.timedelta(hours=9))
    now_jst = now.strftime("%Y/%m/%d %H:%M")
    ym = now.strftime("%Y年%m月")

    active_events, upcoming_events = detect_events(now)

    # --- SEO: タイトル / description は生成日ベースで動的生成 ---
    page_title = ("人気商品 楽天・Amazon価格比較ランキング"
                  f"（{ym}最新）｜モバイルバッテリー・ワイヤレスイヤホン・"
                  "防災グッズ・ふるさと納税・プロテイン")
    page_desc = (f"{ym}最新の人気商品ランキングTOP15を5ジャンルで毎日自動更新。"
                 "楽天市場とAmazonの価格を比較し、レビュー評価と選び方のポイント付きで紹介します。")

    # カテゴリ別SEO (タブ切替時にJSで title / description を書き換える用)
    cat_seo = {}
    for cat in CATEGORIES:
        cat_seo[cat["id"]] = {
            "title": cat["seo_title"].format(ym=ym),
            "desc": cat["seo_desc"].format(ym=ym),
        }
    cat_seo_json = json.dumps(cat_seo, ensure_ascii=False)

    # --- イベントバナー (生成時点の判定結果をサーバ側で描画) ---
    banners_html = "".join(event_banner_html(ev) for ev in active_events)
    banners_html += "".join(event_banner_html(ev, upcoming=True)
                            for ev in upcoming_events)
    events_js_json = json.dumps(events_json_for_js(active_events, upcoming_events),
                                ensure_ascii=False)

    # --- フッターのAmazon注記 (a_id有無で切り替え) ---
    if MOSHIMO_AMAZON_AID:
        amazon_note = "Amazonのボタンは「もしもアフィリエイト」経由のアフィリエイトリンクです。"
    else:
        amazon_note = "Amazonのボタンは商品検索ページへのリンクです(アフィリエイトリンクではありません)。"

    tabs_html = ""
    sections_html = ""

    for idx, cat in enumerate(CATEGORIES):
        active_class = "active" if idx == 0 else ""
        display_style = "block" if idx == 0 else "none"
        tabs_html += (f"<button class=\"tab-btn {active_class}\" "
                      f"onclick=\"switchTab('{cat['id']}', this)\">"
                      f"{html.escape(cat['name'])}</button>\n")

        items = sort_by_price(list(all_data.get(cat["id"], [])))
        cards_html = ""
        for item in items:
            # 商品名・画像は楽天の原文のまま(改変・トリミングなし)。
            safe_title = html.escape(item["title"])
            safe_price = html.escape(item["price"])
            # 画像はアスペクト比を保って表示(object-fit: contain、リサイズ加工なし)。
            if item["img"]:
                img_tag = (f"<img src=\"{html.escape(item['img'])}\" alt=\"{safe_title}\" "
                           f"loading=\"lazy\" decoding=\"async\">")
            else:
                img_tag = "<div class=\"no-img\">No Image</div>"

            score = item.get("review_score")
            count = item.get("review_count")
            if score is not None and count is not None:
                review_line = f"レビュー平均 ★{score}（{count:,}件）"
            elif score is not None:
                review_line = f"レビュー平均 ★{score}"
            elif count is not None:
                review_line = f"レビュー {count:,}件"
            else:
                review_line = "レビュー情報はリンク先でご確認ください"

            comments = auto_comment(item, cat)
            reco_text = " ".join(comments) if comments else ""
            guide = cat["guide"]
            guide_html = f"""
                <div class="guide-box">
                    <p class="guide-line"><span class="guide-label">おすすめな人：</span>{html.escape(guide['for_who'])} {html.escape(reco_text)}</p>
                    <p class="guide-line"><span class="guide-label">選び方のポイント：</span>{html.escape(guide['points'])}</p>
                    <p class="guide-line"><span class="guide-label">注意点：</span>{html.escape(guide['caution'])}</p>
                </div>"""

            cards_html += f"""
            <article class="item-card">
                <div class="rank-badge rank-{item['rank']}">{item['rank']}位</div>
                <div class="item-img">{img_tag}</div>
                <div class="item-info">
                    <h3 class="item-title">{safe_title}</h3>
                    <div class="item-price">{safe_price}</div>
                    <div class="review-line">{html.escape(review_line)}</div>
                    {guide_html}
                    <p class="price-note">{PRICE_NOTE}</p>
                    <div class="btn-group">
                        <a href="{html.escape(item['rakuten_url'])}" target="_blank" rel="nofollow sponsored noopener" class="btn btn-rakuten">楽天市場で詳細・最新価格を見る</a>
                        <a href="{html.escape(item['amazon_url'])}" target="_blank" rel="nofollow sponsored noopener" class="btn btn-amazon">Amazonで価格を見る</a>
                    </div>
                </div>
            </article>
            """

        if not cards_html:
            cards_html = '<p class="empty-msg">現在データを取得中です。次回の自動更新をお待ちください。</p>'

        compare_html = comparison_table_html(cat, items)
        sections_html += f"""
        <section id="sec-{cat['id']}" class="category-section" style="display: {display_style};">
            <h2 class="section-title">{html.escape(cat['name'])} 人気ランキング TOP{len(items)}</h2>
            <p class="section-intro">{html.escape(cat['intro'])}</p>
            {compare_html}
            <div class="item-list">
                {cards_html}
            </div>
        </section>
        """

    json_ld = json.dumps(build_json_ld(
        {cat["id"]: sort_by_price(list(all_data.get(cat["id"], [])))
         for cat in CATEGORIES}, now_jst), ensure_ascii=False)

    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{html.escape(page_title)}</title>
    <meta name="description" content="{html.escape(page_desc)}">
    <link rel="canonical" href="{SITE_URL}">
    <meta property="og:type" content="website">
    <meta property="og:title" content="{html.escape(page_title)}">
    <meta property="og:description" content="{html.escape(page_desc)}">
    <meta property="og:url" content="{SITE_URL}">
    <meta property="og:site_name" content="{html.escape(SITE_NAME)}">
    <script type="application/ld+json">{json_ld}</script>
    <style>
        /* ===== モバイルファースト ===== */
        :root {{
            --rakuten: #bf0000;
            --amazon: #ff9900;
            --bg: #f4f6f9;
            --card: #ffffff;
            --text: #222222;
            --muted: #64748b;
        }}
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Hiragino Sans", "Noto Sans JP", sans-serif; background: var(--bg); color: var(--text); line-height: 1.6; }}
        /* [1] PR表記: ページ最上部の目立つ位置に常時表示 */
        .pr-notice {{ background: #fef3c7; color: #92400e; border-bottom: 2px solid #f59e0b; padding: 10px 14px; text-align: center; font-size: 0.9rem; font-weight: bold; }}
        .pr-notice small {{ display: block; font-weight: normal; font-size: 0.78rem; margin-top: 2px; }}
        header {{ background: #1e293b; color: #fff; padding: 20px 16px; text-align: center; }}
        header h1 {{ font-size: 1.35rem; margin-bottom: 6px; line-height: 1.4; }}
        .update-time {{ font-size: 0.9rem; color: #e2e8f0; font-weight: bold; }}
        .update-note {{ font-size: 0.78rem; color: #cbd5e1; margin-top: 2px; }}
        /* イベントバナー */
        .event-banner {{ max-width: 900px; margin: 12px auto 0; padding: 12px 16px; border-radius: 10px; color: #fff; background: linear-gradient(135deg, #dc2626, #ea580c); box-shadow: 0 2px 8px rgba(0,0,0,0.15); }}
        .event-banner.event-marathon {{ background: linear-gradient(135deg, #7c3aed, #db2777); }}
        .event-banner.event-thanksgiving {{ background: linear-gradient(135deg, #0f766e, #059669); }}
        .event-banner.event-five-zero {{ background: linear-gradient(135deg, #1d4ed8, #0284c7); }}
        .event-banner.event-upcoming {{ background: #475569; }}
        .event-title {{ font-size: 1rem; font-weight: bold; }}
        .event-pred {{ background: #fff; color: #dc2626; font-size: 0.72rem; padding: 1px 6px; border-radius: 999px; vertical-align: middle; }}
        .event-sub {{ font-size: 0.82rem; margin-top: 4px; }}
        .event-sub a {{ color: #fff; font-weight: bold; text-decoration: underline; }}
        .tab-bar {{ display: flex; flex-wrap: wrap; justify-content: center; gap: 8px; padding: 12px; background: #fff; border-bottom: 1px solid #e2e8f0; position: sticky; top: 0; z-index: 100; }}
        .tab-btn {{ padding: 10px 16px; border: 1px solid #cbd5e1; border-radius: 999px; background: #f8fafc; color: #334155; font-size: 0.9rem; font-weight: bold; cursor: pointer; min-height: 44px; }}
        .tab-btn.active {{ background: #1e293b; color: #fff; border-color: #1e293b; }}
        main {{ max-width: 900px; margin: 16px auto; padding: 0 12px 24px; }}
        .section-title {{ font-size: 1.2rem; margin-bottom: 8px; padding-left: 10px; border-left: 4px solid var(--rakuten); }}
        .section-intro {{ font-size: 0.88rem; color: #475569; margin-bottom: 16px; }}
        /* 比較表 */
        .compare-block {{ background: #fff; border-radius: 10px; padding: 14px; margin-bottom: 18px; box-shadow: 0 2px 6px rgba(0,0,0,0.06); }}
        .compare-title {{ font-size: 1rem; margin-bottom: 4px; }}
        .compare-range {{ font-size: 0.85rem; color: var(--muted); margin-bottom: 8px; }}
        .compare-wrap {{ overflow-x: auto; -webkit-overflow-scrolling: touch; }}
        .compare-table {{ width: 100%; min-width: 560px; border-collapse: collapse; font-size: 0.85rem; }}
        .compare-table th, .compare-table td {{ border: 1px solid #e2e8f0; padding: 8px; text-align: left; vertical-align: top; }}
        .compare-table thead th {{ background: #1e293b; color: #fff; text-align: center; }}
        .compare-table tbody th {{ background: #f8fafc; white-space: nowrap; width: 92px; }}
        .compare-price {{ font-weight: bold; color: var(--rakuten); white-space: nowrap; }}
        /* 商品カード */
        .item-list {{ display: flex; flex-direction: column; gap: 16px; }}
        .item-card {{ background: var(--card); border-radius: 10px; padding: 16px 14px 14px; box-shadow: 0 2px 6px rgba(0,0,0,0.06); position: relative; }}
        .rank-badge {{ position: absolute; top: 0; left: 0; background: #475569; color: #fff; font-size: 0.8rem; font-weight: bold; padding: 3px 10px; border-radius: 10px 0 8px 0; }}
        .rank-1 {{ background: #d97706; }}
        .rank-2 {{ background: #64748b; }}
        .rank-3 {{ background: #b45309; }}
        /* 画像は原文のまま・アスペクト比を保って表示(トリミング・リサイズ加工なし) */
        .item-img {{ width: 150px; height: 150px; margin: 12px auto 8px; display: flex; align-items: center; justify-content: center; background: #fff; }}
        .item-img img {{ max-width: 100%; max-height: 100%; width: auto; height: auto; object-fit: contain; border-radius: 6px; }}
        .item-info {{ min-width: 0; }}
        .item-title {{ font-size: 0.98rem; font-weight: 600; margin-bottom: 8px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }}
        .item-price {{ font-size: 1.3rem; font-weight: bold; color: var(--rakuten); margin-bottom: 2px; }}
        .review-line {{ font-size: 0.85rem; color: #b45309; font-weight: bold; margin-bottom: 8px; }}
        .guide-box {{ background: #f8fafc; border-left: 3px solid #0ea5e9; border-radius: 0 6px 6px 0; padding: 10px 12px; margin-bottom: 10px; }}
        .guide-line {{ font-size: 0.85rem; margin-bottom: 4px; }}
        .guide-line:last-child {{ margin-bottom: 0; }}
        .guide-label {{ font-weight: bold; }}
        .price-note {{ font-size: 0.75rem; color: var(--muted); margin-bottom: 10px; }}
        .btn-group {{ display: flex; flex-direction: column; gap: 8px; }}
        /* [2] 親指で押しやすい幅広CTA (高さ48px以上・全幅) */
        .btn {{ display: flex; align-items: center; justify-content: center; min-height: 48px; width: 100%; text-align: center; padding: 12px 16px; border-radius: 8px; text-decoration: none; font-weight: bold; font-size: 1rem; }}
        .btn-rakuten {{ background: var(--rakuten); color: #fff; }}
        .btn-amazon {{ background: var(--amazon); color: #111; }}
        footer {{ text-align: center; padding: 24px 12px; font-size: 0.8rem; color: var(--muted); background: #fff; border-top: 1px solid #e2e8f0; }}
        footer p {{ margin-bottom: 6px; }}
        .empty-msg {{ background: #fff; border-radius: 10px; padding: 20px; text-align: center; }}
        /* ===== 幅700px以上(タブレット・PC) ===== */
        @media (min-width: 700px) {{
            header h1 {{ font-size: 1.6rem; }}
            .item-card {{ display: flex; gap: 16px; align-items: flex-start; }}
            .item-img {{ width: 150px; height: 150px; flex-shrink: 0; margin: 14px 0 0; }}
            .item-info {{ flex: 1; }}
            .btn-group {{ flex-direction: row; }}
            .btn {{ width: auto; flex: 1; }}
        }}
    </style>
</head>
<body>
    <div class="pr-notice">{PR_NOTICE}<small>当サイトのリンクから商品を購入すると、サイト運営者に紹介料が支払われる場合があります。{html.escape(amazon_note)}</small></div>
    <header>
        <h1>人気商品 楽天・Amazon価格比較ランキング</h1>
        <div class="update-time">最終自動更新: {now_jst}（毎日朝7:00更新）</div>
        <div class="update-note">価格は取得時点のものです。購入前にリンク先で最新価格をご確認ください。</div>
    </header>
    <div id="event-banners">
        {banners_html}
    </div>
    <nav class="tab-bar">
        {tabs_html}
    </nav>
    <main>
        {sections_html}
    </main>
    <footer>
        <p>{PR_NOTICE}</p>
        <p>{html.escape(amazon_note)}</p>
        <p>※本サイトはアフィリエイトプログラムに参加しています。価格・在庫・ポイント倍率は変動します。最新情報は各ショップの商品ページでご確認ください。</p>
        <p>※商品画像・商品名は楽天市場の情報をそのまま表示しています。最終更新: {now_jst}</p>
    </footer>
    <script>
        const CAT_SEO = {cat_seo_json};
        const EVENT_DATA = {events_js_json};
        function switchTab(catId, btn) {{
            document.querySelectorAll('.category-section').forEach(el => el.style.display = 'none');
            document.getElementById('sec-' + catId).style.display = 'block';
            document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            // カテゴリ別のSEOタイトル / description に切り替え
            const seo = CAT_SEO[catId];
            if (seo) {{
                document.title = seo.title;
                const meta = document.querySelector('meta[name="description"]');
                if (meta) meta.setAttribute('content', seo.desc);
            }}
            window.scrollTo({{ top: 0, behavior: 'smooth' }});
        }}
        // イベントバナーの読み込み時再判定(生成は毎朝7時だが、20時開始のセール等に
        // 日中の閲覧でも対応するため、閲覧時の日本時間で判定し直して不足分を追加する)
        function jstNow() {{
            const d = new Date();
            return new Date(d.getTime() + (d.getTimezoneOffset() + 540) * 60000);
        }}
        function fmtPeriod(start, end) {{
            const s = new Date(start), e = new Date(end);
            const p = (x) => x.getMonth() + 1 + '/' + x.getDate() + ' ' +
                String(x.getHours()).padStart(2, '0') + ':' + String(x.getMinutes()).padStart(2, '0');
            return p(s) + '〜' + p(e);
        }}
        function bannerEl(ev, upcoming) {{
            const div = document.createElement('div');
            div.className = 'event-banner' + (upcoming ? ' event-upcoming' : ' event-' + ev.kind);
            div.setAttribute('data-event', ev.key);
            const pred = ev.predicted ? ' <span class="event-pred">開催予測</span>' : '';
            const period = fmtPeriod(ev.start, ev.end);
            const title = upcoming
                ? 'まもなく開催！ ' + ev.name + pred + '（' + period + '〜）'
                : ev.name + '開催中！' + pred + '（' + period + '）';
            const sub = upcoming
                ? '開始したら上のボタンからエントリーをお忘れなく。'
                : ev.benefit + ' ※エントリーが必要です。';
            let link = '';
            if (ev.url) link = ' <a href="' + ev.url + '" target="_blank" rel="noopener">公式ページでエントリーする</a>';
            let foot = '';
            if (['supersale', 'marathon', 'thanksgiving'].includes(ev.kind)) {{
                foot = '<div class="event-sub">※ふるさと納税はポイント付与の対象外です。条件は公式ページでご確認ください。</div>';
            }}
            div.innerHTML = '<div class="event-title">' + title + '</div>' +
                '<div class="event-sub">' + sub + link + '</div>' + foot;
            return div;
        }}
        function refreshEventBanners() {{
            const wrap = document.getElementById('event-banners');
            if (!wrap) return;
            const now = jstNow();
            const show = (list, upcoming) => {{
                list.forEach(ev => {{
                    const start = new Date(ev.start), end = new Date(ev.end);
                    const isActive = upcoming
                        ? (start - now > 0 && start - now <= 48 * 3600 * 1000)
                        : (start <= now && now <= end);
                    if (!isActive) return;
                    const key = ev.key + (upcoming ? '-upcoming' : '');
                    if (wrap.querySelector('[data-event="' + key + '"]')) return;
                    const el = bannerEl(ev, upcoming);
                    el.setAttribute('data-event', key);
                    // 開催中のバナーが出たら、同じイベントの「まもなく開催」予告は消す
                    if (!upcoming) {{
                        const pre = wrap.querySelector('[data-event="' + ev.key + '-upcoming"]');
                        if (pre) pre.remove();
                    }}
                    wrap.appendChild(el);
                }});
            }};
            // 5と0のつく日はクライアント側でも判定(日付ルール)
            const fiveZero = {{ key: 'five-zero', name: '5と0のつく日',
                benefit: 'エントリー＆楽天カード利用でポイント5倍',
                url: null, predicted: false, kind: 'five-zero',
                start: new Date(now.getFullYear(), now.getMonth(), now.getDate(), 0, 0).toISOString(),
                end: new Date(now.getFullYear(), now.getMonth(), now.getDate(), 23, 59).toISOString() }};
            const all = EVENT_DATA.active.concat(EVENT_DATA.upcoming);
            if ([5, 10, 15, 20, 25, 30].includes(now.getDate()) &&
                !all.some(e => e.key === 'five-zero')) {{
                all.push(fiveZero);
            }}
            show(all.filter(e => EVENT_DATA.active.some(a => a.key === e.key) || e.key === 'five-zero'), false);
            show(all.filter(e => EVENT_DATA.upcoming.some(a => a.key === e.key)), true);
        }}
        document.addEventListener('DOMContentLoaded', refreshEventBanners);
    </script>
</body>
</html>
"""

    return html_content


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

    now_jst = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)
    active, upcoming = detect_events(now_jst)
    print("Active events:", [e["name"] for e in active] or "なし")
    print("Upcoming events:", [e["name"] for e in upcoming] or "なし")

    html_content = generate_html(all_data, now=now_jst)
    with open("index.html", "w", encoding="utf-8") as f:
        f.write(html_content)
    print("Successfully generated multi-category index.html")


if __name__ == "__main__":
    main()
