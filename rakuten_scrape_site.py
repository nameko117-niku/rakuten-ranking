"""
楽天・Amazon 価格比較ランキングサイト生成スクリプト v3
=====================================================
GitHub Actions (毎日朝7:00 JST) で実行され、楽天市場から8ジャンルの
人気商品を取得して静的HTML (index.html + 特化ページ4件) を生成する。

v3 の改善点:
  [1] 即時絞り込みフィルター (ページリロードなし)
      - 各カテゴリ上部にチップボタン(すべて / 送料無料 / 3,000円以下 /
        5,000円以下 / レビュー4.5以上 / ポイント2倍以上)を追加
      - 該当件数表示 + 0件時のフォールバック表示(条件リセットボタン付き)
  [2] お得感バッジの自動表示
      - カード表示テキストから抽出したポイント倍率・送料無料・レビュー件数・
        平均点をもとに「ポイント○倍」「送料無料」「レビュー○件突破」
        「高評価 ★4.5以上」を自動表示(データが無い項目は出さない)
  [3] 季節特化ページ (専用URL・専用SEO)
      - ふるさと納税 / クリスマスプレゼント・ギフト / おせち・カニ・年末年始グルメ /
        冬物家電・防寒グッズ の4ページを {slug}/index.html として生成
      - 全ページに季節特集ナビ(トップ + 特化ページ4件への導線)を追加
  [4] 集客の自動化
      - sitemap.xml / robots.txt をビルド時に静的生成
        (Workerスクリプト worker.js には同内容の動的エンドポイントも用意)
      - featured.json をビルド時に生成。Workerの scheduled ハンドラが
        これを読んで X へ毎日1投稿する(worker.js 参照)。
        ※ Xアカウント @wnv2ao は2026-12-01の異議申立て却下後も停止中のため、
        復旧するまで投稿は失敗する。コードは復旧後にそのまま使える。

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
import os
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
# Amazon注記 (a_id有無で切り替え)
# ==========================================
AMAZON_NOTE_AFFILIATE = "Amazonのボタンは「もしもアフィリエイト」経由のアフィリエイトリンクです。"
AMAZON_NOTE_SEARCH = "Amazonのボタンは商品検索ページへのリンクです(アフィリエイトリンクではありません)。"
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


def parse_point_rate(card_text):
    """カード表示テキストからポイント倍率をベストエフォートで抽出する。

    検索結果には「ポイント2倍」「ポイント最大10倍」のような表示が出ることがある。
    取れなければ None。表示が「ポイントアップ」のみ等、数値が無い場合も None。
    """
    if not card_text:
        return None
    text = re.sub(r"\s+", " ", card_text)
    m = re.search(r"ポイント[^0-9]{0,6}(\d+(?:\.\d+)?)\s*倍", text)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return None
    return None


def parse_postage_free(card_text):
    """カード表示テキストに「送料無料」(または送料0円)があれば True。

    楽天の検索結果は送料無料の商品にその旨を表示する。表示が無い場合は
    送料あり・不明として False を返す(フィルタでは「送料無料確定」のみ対象)。
    """
    if not card_text:
        return False
    return ("送料無料" in card_text) or ("送料0円" in card_text)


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


def badges_for(item):
    """お得感バッジの自動表示ルール。取得済みデータの事実からのみ判定する。

    返り値は (CSSクラス, 表示テキスト) のリスト。
    データが取れなかった項目はバッジを出さない(断定しない)。
    """
    badges = []
    rate = item.get("point_rate")
    if rate is not None and rate >= 2:
        badges.append(("badge-point", f"ポイント{rate:g}倍"))
    if item.get("postage_free"):
        badges.append(("badge-postage", "送料無料"))
    count = item.get("review_count")
    if count is not None and count >= 1000:
        badges.append(("badge-review", f"レビュー{count:,}件突破"))
    elif count is not None and count >= 100:
        badges.append(("badge-review", "レビュー100件突破"))
    score = item.get("review_score")
    if score is not None and score >= 4.5:
        badges.append(("badge-high", f"高評価 ★{score}"))
    return badges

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
# 注意: このスクリプトは楽天市場の検索結果ページをスクレイピングしており、
# 楽天API(楽天市場API)は使っていない。そのため pointRate / postageFlag 等の
# APIフィールドは存在せず、カードの表示テキストからベストエフォートで抽出する。
# 楽天側の表示変更で取れなくなった項目は None / False になり、バッジ・
# フィルタはその項目を出さない(誤った表示はしない)。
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

            # レビュー・ポイント・送料情報はカード全体の表示テキストから抽出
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
                "point_rate": parse_point_rate(card_text),
                "postage_free": parse_postage_free(card_text),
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
# イベントバナー HTML (生成時点の判定結果をサーバ側で描画)
# ==========================================
def build_banners_html(events):
    active, upcoming = events
    out = "".join(event_banner_html(ev) for ev in active)
    out += "".join(event_banner_html(ev, upcoming=True) for ev in upcoming)
    return out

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
# cats を指定するとそのカテゴリのみの ItemList を作る(特化ページ用)。
# ==========================================
def build_json_ld(all_data, now_str, cats=None):
    cats = cats if cats is not None else CATEGORIES
    graph = [{
        "@type": "WebSite",
        "name": SITE_NAME,
        "url": SITE_URL,
        "inLanguage": "ja",
        "description": "楽天市場とAmazonの価格を毎日自動更新で比較するランキングサイト。",
    }]
    for cat in cats:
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
# 季節特化カテゴリ (専用ページを持つ)
# ふるさと納税は CATEGORIES にもあるが、12月の駆け込み需要に合わせて専用ページも作る。
# ==========================================
def _seasonal(cat_dict, slug):
    d = dict(cat_dict)
    d["slug"] = slug
    return d


SEASONAL_CATEGORIES = [
    _seasonal(next(c for c in CATEGORIES if c["id"] == "furusato"), "furusato"),
    _seasonal(_cat(
        "christmas", "クリスマスプレゼント・ギフト", "クリスマスプレゼント",
        "クリスマスプレゼント・ギフト 最安値ランキング（{ym}最新）｜楽天・Amazon価格比較",
        "{ym}最新のクリスマスプレゼント・ギフトランキングTOP15。楽天とAmazonの価格を毎日自動更新で比較。相手別・予算別の選び方とレビュー評価付き。",
        "恋人・家族・友達へのクリスマスギフトを価格の安い順に並べています。相手の好みと予算を決めてから選ぶのがコツです。",
        "恋人・家族・友達へのプレゼントを探している人、予算内で喜ばれるギフトを探している人におすすめです。",
        "相手の好み・年齢、予算、ラッピング対応の有無、配送日時指定ができるかどうかをチェック。",
        "人気商品は12月中旬以降に売り切れることがあります。早めの注文を。"), "christmas"),
    _seasonal(_cat(
        "osechi", "おせち・カニ・年末年始グルメ", "おせち",
        "おせち・カニ・年末年始グルメ 最安値ランキング（{ym}最新）｜楽天・Amazon価格比較",
        "{ym}最新のおせち・カニ・年末年始グルメランキングTOP15。楽天とAmazonの価格を毎日自動更新で比較。人数・配送日の選び方とレビュー評価付き。",
        "年末年始の食卓を彩るおせち・カニ・グルメを価格の安い順に並べています。人数分と冷蔵・冷凍、配送日の指定が選び方のポイントです。",
        "家族で囲む年末年始の食卓を用意したい人、おせち・カニを初めて注文する人におすすめです。",
        "人数分あるか、冷蔵・冷凍の別、配送日の指定、賞味期限をチェック。",
        "人気のおせち・カニは12月中旬には売り切れることが多いため、早めの予約を。"), "osechi"),
    _seasonal(_cat(
        "winter", "冬物家電・防寒グッズ", "防寒グッズ",
        "冬物家電・防寒グッズ 最安値ランキング（{ym}最新）｜楽天・Amazon価格比較",
        "{ym}最新の冬物家電・防寒グッズ最安値ランキングTOP15。楽天とAmazonの価格を毎日自動更新で比較。暖かさ・電気代・安全性の選び方とレビュー評価付き。",
        "ヒーター・電気毛布・防寒小物など、冬を暖かく過ごすアイテムを価格の安い順に並べています。暖かさと電気代のバランスが選び方のコツです。",
        "寒い部屋を暖かくしたい人、電気代を抑えながら防寒したい人におすすめです。",
        "暖房能力・対応畳数、消費電力、タイマーや転倒時オフなどの安全機能をチェック。",
        "暖房器具は火災・低温やけどのリスクがあるため、安全機能と正しい使い方の確認を。"), "winter"),
]

# 追加でスクレイピングするキーワード(既存5ジャンル + 新規3ジャンル)
SEASONAL_KEYWORDS = [c for c in SEASONAL_CATEGORIES if c["id"] not in ("furusato",)]


def seasonal_nav_html(active_slug=None):
    """全ページ共通の季節特集ナビ。トップ + 特化ページ4件への導線。"""
    home_cls = "season-link active" if active_slug is None else "season-link"
    links = [f"<a href=\"{SITE_URL}\" class=\"{home_cls}\">トップ</a>"]
    for cat in SEASONAL_CATEGORIES:
        cls = "season-link active" if cat["slug"] == active_slug else "season-link"
        links.append(
            f"<a href=\"{SITE_URL}{cat['slug']}/\" class=\"{cls}\">"
            f"{html.escape(cat['name'])}</a>")
    return ("<nav class=\"season-nav\"><span class=\"season-label\">季節特集</span>"
            + "".join(links) + "</nav>")


# ==========================================
# フィルタUI (即時絞り込み・ページリロードなし)
# ==========================================
FILTER_CHIPS = [
    ("all", "すべて"),
    ("postage", "送料無料"),
    ("price3000", "3,000円以下"),
    ("price5000", "5,000円以下"),
    ("review45", "レビュー4.5以上"),
    ("point2", "ポイント2倍以上"),
]


def card_html(item, cat):
    """商品カード1件分。フィルタ用の data 属性とお得感バッジ付き。"""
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

    # お得感バッジ(取得データの事実からのみ。取れなかった項目は出さない)
    badges = badges_for(item)
    badges_html = ""
    if badges:
        spans = "".join(
            f"<span class=\"badge {cls}\">{html.escape(text)}</span>"
            for cls, text in badges)
        badges_html = f"<div class=\"badges\">{spans}</div>"

    # フィルタ用の data 属性(不明な項目は空文字 = その条件では対象外)
    price_attr = "" if item.get("price_value") is None else str(item["price_value"])
    review_attr = "" if score is None else str(score)
    postage_attr = "1" if item.get("postage_free") else "0"
    point_attr = "" if item.get("point_rate") is None else str(item["point_rate"])

    return f"""
    <article class="item-card" data-price="{price_attr}" data-review="{review_attr}" data-postage="{postage_attr}" data-point="{point_attr}">
        <div class="rank-badge rank-{item['rank']}">{item['rank']}位</div>
        <div class="item-img">{img_tag}</div>
        <div class="item-info">
            {badges_html}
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


def category_section_html(cat, items, display_style="block"):
    """カテゴリ1件分のセクション(比較表 + フィルタUI + 商品カード)。トップ・特化ページ共通。"""
    items = sort_by_price(list(items))
    cards_html = "".join(card_html(item, cat) for item in items)
    if not cards_html:
        cards_html = '<p class="empty-msg">現在データを取得中です。次回の自動更新をお待ちください。</p>'

    chips_html = "".join(
        f"<button class=\"chip{' active' if key == 'all' else ''}\" "
        f"data-filter=\"{key}\" "
        f"onclick=\"applyFilter('{cat['id']}', '{key}', this)\">{label}</button>"
        for key, label in FILTER_CHIPS)

    compare_html = comparison_table_html(cat, items)
    return f"""
    <section id="sec-{cat['id']}" class="category-section" style="display: {display_style};">
        <h2 class="section-title">{html.escape(cat['name'])} 人気ランキング TOP{len(items)}</h2>
        <p class="section-intro">{html.escape(cat['intro'])}</p>
        {compare_html}
        <div class="filter-bar">
            <div class="chips">{chips_html}</div>
            <div class="filter-count" id="count-{cat['id']}">該当：{len(items)}件</div>
        </div>
        <div class="filter-empty" id="empty-{cat['id']}" style="display: none;">
            <p>条件に合う商品がありませんでした。条件を変えてお試しください。</p>
            <button class="chip" onclick="resetFilter('{cat['id']}')">条件をリセット</button>
        </div>
        <div class="item-list">
            {cards_html}
        </div>
    </section>
    """

# ==========================================
# トップページ生成
# ==========================================
def generate_html(all_data, now_jst, events):
    ym = now_jst.strftime("%Y年%m月")
    amazon_note = (AMAZON_NOTE_AFFILIATE if MOSHIMO_AMAZON_AID else AMAZON_NOTE_SEARCH)

    sections = ""
    tabs = ""
    tab_meta = {}
    for i, cat in enumerate(CATEGORIES):
        items = sort_by_price(list(all_data.get(cat["id"], [])))
        active = " active" if i == 0 else ""
        tabs += (f"<button class=\"tab-btn{active}\" "
                 f"onclick=\"switchTab('{cat['id']}', this)\">{html.escape(cat['name'])}</button>")
        sections += category_section_html(cat, items, display_style="block" if i == 0 else "none")
        tab_meta[cat["id"]] = {
            "title": cat["seo_title"].format(ym=ym),
            "desc": cat["seo_desc"].format(ym=ym),
        }

    page_title = f"人気商品 楽天・Amazon価格比較ランキング（{ym}最新）｜毎日自動更新"
    page_desc = (f"{ym}最新。楽天市場とAmazonの価格を毎日自動更新で比較。"
                 "モバイルバッテリー・ワイヤレスイヤホン・防災グッズ・"
                 "ふるさと納税・プロテインの人気商品を価格の安い順にランキング。")
    banners_html = build_banners_html(events)
    json_ld = build_json_ld(all_data, now_jst.strftime("%Y-%m-%d"))
    return render_page(
        page_title=page_title, page_desc=page_desc,
        h1="人気商品 楽天・Amazon価格比較ランキング",
        show_tabs=True, tabs_html=tabs, sections_html=sections,
        banners_html=banners_html, nav_html_str=seasonal_nav_html(None),
        json_ld=json_ld, now_jst=now_jst, amazon_note=amazon_note,
        tab_meta=tab_meta, events=events)


# ==========================================
# 季節特化ページ生成 (専用URL・専用SEO)
# ==========================================
def build_category_page(cat, items, now_jst, events):
    ym = now_jst.strftime("%Y年%m月")
    amazon_note = (AMAZON_NOTE_AFFILIATE if MOSHIMO_AMAZON_AID else AMAZON_NOTE_SEARCH)
    section = category_section_html(cat, items, display_style="block")
    banners_html = build_banners_html(events)
    json_ld = build_json_ld(
        {cat["id"]: sort_by_price(list(items))},
        now_jst.strftime("%Y-%m-%d"), cats=[cat])
    return render_page(
        page_title=cat["seo_title"].format(ym=ym),
        page_desc=cat["seo_desc"].format(ym=ym),
        h1=f"{cat['name']} 人気ランキング",
        show_tabs=False, tabs_html="", sections_html=section,
        banners_html=banners_html, nav_html_str=seasonal_nav_html(cat["slug"]),
        json_ld=json_ld, now_jst=now_jst, amazon_note=amazon_note,
        canonical=f"{SITE_URL}{cat['slug']}/", tab_meta={}, events=events)


# ==========================================
# sitemap.xml / robots.txt (静的ファイルとして生成・コミット)
# Workerスクリプト(worker.js)にも同内容の動的エンドポイントがある。
# 現在の構成(Workers Static Assets)ではこちらの静的ファイルが配信される。
# ==========================================
def build_sitemap_xml(now_jst):
    lastmod = now_jst.strftime("%Y-%m-%d")
    urls = [(SITE_URL, "1.0")]
    for cat in SEASONAL_CATEGORIES:
        urls.append((f"{SITE_URL}{cat['slug']}/", "0.8"))
    entries = "".join(
        f"  <url><loc>{loc}</loc><lastmod>{lastmod}</lastmod>"
        f"<changefreq>daily</changefreq><priority>{p}</priority></url>\n"
        for loc, p in urls)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + entries + '</urlset>\n')


def build_robots_txt():
    return ("User-agent: *\n"
            "Allow: /\n\n"
            f"Sitemap: {SITE_URL}sitemap.xml\n")


# ==========================================
# featured.json (X自動投稿の元ネタ。毎日ビルド時に更新)
# Workerの scheduled ハンドラがこれを読んで投稿文を作る。
# ==========================================
def build_featured_json(all_data, now_jst, events):
    active, upcoming = events
    # 日替わりで注目カテゴリを回す(全8ジャンルを循環)。1日1投稿。
    cats = CATEGORIES + SEASONAL_KEYWORDS
    featured_cat = cats[now_jst.timetuple().tm_yday % len(cats)]
    items = sort_by_price(list(all_data.get(featured_cat["id"], [])))
    if not items:
        # 回ってきたカテゴリが取得失敗で空の場合、商品があるカテゴリにフォールバック
        for c in cats:
            items = sort_by_price(list(all_data.get(c["id"], [])))
            if items:
                featured_cat = c
                break
    rank1 = items[0] if items else None
    data = {
        "date": now_jst.strftime("%Y-%m-%d"),
        "updated": now_jst.strftime("%Y/%m/%d %H:%M"),
        "featured_category": featured_cat["id"],
        "featured_category_name": featured_cat["name"],
        "rank1": ({
            "title": rank1["title"],
            "price": rank1["price"],
            "price_value": rank1["price_value"],
            "url": rank1["rakuten_url"],
        } if rank1 else None),
        "events": [name for name, _, _ in active],
        "five_zero": any(name == "5と0のつく日" for name, _, _ in active),
        "site_url": SITE_URL,
    }
    return json.dumps(data, ensure_ascii=False, indent=2)

# ==========================================
# ページ全体テンプレート (トップ・特化ページ共通)
# ==========================================
def render_page(*, page_title, page_desc, h1, show_tabs, tabs_html, sections_html,
                banners_html, nav_html_str, json_ld, now_jst, amazon_note,
                canonical=None, tab_meta=None, events=None):
    ym = now_jst.strftime("%Y年%m月")
    updated_str = now_jst.strftime("%Y/%m/%d %H:%M")
    json_ld_str = json.dumps(json_ld, ensure_ascii=False)
    tab_meta_json = json.dumps(tab_meta or {}, ensure_ascii=False)
    events_json = (json.dumps(events_json_for_js(*events), ensure_ascii=False)
                   if events else "null")
    canonical_url = canonical or SITE_URL
    tab_bar_html = f'<div class="tab-bar">{tabs_html}</div>' if show_tabs else ""
    head_html = f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html.escape(page_title)}</title>
<meta name="description" content="{html.escape(page_desc)}">
<link rel="canonical" href="{html.escape(canonical_url)}">
<meta property="og:type" content="website">
<meta property="og:title" content="{html.escape(page_title)}">
<meta property="og:description" content="{html.escape(page_desc)}">
<meta property="og:url" content="{html.escape(canonical_url)}">
<script type="application/ld+json">{json_ld_str}</script>
<style>
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{ font-family: -apple-system, "Hiragino Kaku Gothic ProN", "Noto Sans JP", sans-serif; background: #f5f5f5; color: #333; line-height: 1.6; }}
.pr-bar {{ background: #fff3cd; border-bottom: 2px solid #e6a817; padding: 10px 14px; text-align: center; }}
.pr-text {{ font-weight: bold; font-size: 14px; color: #7a5c00; }}
.pr-sub {{ font-size: 11px; color: #8a6d1a; margin-top: 2px; }}
.header {{ text-align: center; padding: 20px 14px 10px; background: #fff; }}
.header h1 {{ font-size: 20px; margin-bottom: 6px; }}
.last-updated {{ font-size: 12px; color: #666; }}
.site-note {{ font-size: 12px; color: #888; }}
.season-nav {{ display: flex; gap: 6px; align-items: center; overflow-x: auto; background: #fff; border-top: 1px solid #eee; border-bottom: 1px solid #eee; padding: 8px 10px; }}
.season-label {{ font-size: 12px; font-weight: bold; color: #c0392b; white-space: nowrap; }}
.season-link {{ display: inline-block; white-space: nowrap; font-size: 13px; padding: 6px 12px; border: 1px solid #ddd; border-radius: 999px; color: #333; text-decoration: none; background: #f9f9f9; }}
.season-link.active {{ background: #c0392b; color: #fff; border-color: #c0392b; }}
.event-banner {{ max-width: 900px; margin: 12px auto 0; padding: 12px 16px; border-radius: 10px; color: #fff; background: linear-gradient(135deg, #dc2626, #ea580c); box-shadow: 0 2px 8px rgba(0,0,0,0.15); }}
.event-banner.event-marathon {{ background: linear-gradient(135deg, #7c3aed, #db2777); }}
.event-banner.event-thanksgiving {{ background: linear-gradient(135deg, #0f766e, #059669); }}
.event-banner.event-five-zero {{ background: linear-gradient(135deg, #1d4ed8, #0284c7); }}
.event-banner.event-upcoming {{ background: #475569; }}
.event-banner a {{ color: #fff; }}
.event-title {{ font-weight: bold; font-size: 15px; }}
.event-sub {{ font-size: 12px; margin-top: 4px; }}
.event-pred {{ background: rgba(255,255,255,0.25); padding: 1px 6px; border-radius: 999px; font-size: 11px; }}
.tab-bar {{ display: flex; flex-wrap: wrap; gap: 6px; padding: 12px 10px 4px; justify-content: center; background: #fff; }}
.tab-btn {{ padding: 8px 14px; border: 1px solid #ddd; border-radius: 999px; background: #f9f9f9; font-size: 13px; cursor: pointer; }}
.tab-btn.active {{ background: #2d3436; color: #fff; border-color: #2d3436; }}
.category-section {{ max-width: 1100px; margin: 0 auto; padding: 8px 12px 28px; }}
.section-title {{ font-size: 18px; margin: 12px 0 4px; }}
.section-intro {{ font-size: 13px; color: #555; margin-bottom: 12px; }}
.compare-block {{ background: #fff; border: 1px solid #e0e0e0; border-radius: 8px; padding: 12px; margin-bottom: 16px; }}
.compare-title {{ font-size: 15px; margin-bottom: 6px; }}
.compare-range {{ font-size: 13px; font-weight: bold; color: #c0392b; margin-bottom: 6px; }}
.compare-wrap {{ overflow-x: auto; }}
.compare-table {{ width: 100%; border-collapse: collapse; font-size: 13px; min-width: 520px; }}
.compare-table th, .compare-table td {{ border: 1px solid #ddd; padding: 6px 8px; text-align: left; vertical-align: top; }}
.compare-table thead th {{ background: #f0f0f0; }}
.compare-table tbody th {{ background: #fafafa; white-space: nowrap; width: 90px; }}
.compare-price {{ font-weight: bold; color: #c0392b; }}
.filter-bar {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 12px; }}
.chips {{ display: flex; flex-wrap: wrap; gap: 6px; }}
.chip {{ padding: 7px 13px; border: 1px solid #ddd; border-radius: 999px; background: #fff; font-size: 13px; cursor: pointer; }}
.chip.active {{ background: #0984e3; color: #fff; border-color: #0984e3; }}
.filter-count {{ font-size: 13px; font-weight: bold; color: #555; margin-left: auto; }}
.filter-empty {{ background: #fff; border: 1px dashed #ccc; border-radius: 8px; padding: 16px; text-align: center; margin-bottom: 12px; }}
.filter-empty p {{ font-size: 13px; color: #555; margin-bottom: 10px; }}
.empty-msg {{ font-size: 13px; color: #888; padding: 12px; }}
.item-list {{ display: flex; flex-direction: column; gap: 16px; }}
.item-card {{ position: relative; display: flex; flex-direction: column; background: #fff; border: 1px solid #e0e0e0; border-radius: 10px; overflow: hidden; }}
.rank-badge {{ position: absolute; top: 8px; left: 8px; z-index: 2; background: #2d3436; color: #fff; font-weight: bold; font-size: 13px; padding: 4px 10px; border-radius: 999px; }}
.rank-1 {{ background: #d4a017; }}
.rank-2 {{ background: #7f8c8d; }}
.rank-3 {{ background: #b56a32; }}
.item-img {{ background: #fafafa; text-align: center; padding: 8px; }}
.item-img img {{ max-width: 100%; max-height: 220px; object-fit: contain; }}
.no-img {{ color: #aaa; padding: 40px 0; font-size: 13px; }}
.item-info {{ padding: 12px 14px 14px; }}
.badges {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; }}
.badge {{ display: inline-block; font-size: 12px; font-weight: bold; padding: 3px 9px; border-radius: 999px; color: #fff; }}
.badge-point {{ background: #e17055; }}
.badge-postage {{ background: #00b894; }}
.badge-review {{ background: #0984e3; }}
.badge-high {{ background: #f39c12; }}
.item-title {{ font-size: 15px; margin-bottom: 6px; }}
.item-price {{ font-size: 19px; font-weight: bold; color: #c0392b; margin-bottom: 4px; }}
.review-line {{ font-size: 13px; color: #555; margin-bottom: 8px; }}
.guide-box {{ background: #f8f9fa; border-left: 3px solid #74b9ff; border-radius: 4px; padding: 8px 10px; margin-bottom: 8px; font-size: 13px; }}
.guide-line {{ margin-bottom: 4px; }}
.guide-label {{ font-weight: bold; }}
.price-note {{ font-size: 11px; color: #888; margin-bottom: 10px; }}
.btn-group {{ display: flex; flex-direction: column; gap: 8px; }}
.btn {{ display: block; text-align: center; padding: 13px 10px; border-radius: 8px; font-size: 15px; font-weight: bold; text-decoration: none; min-height: 48px; line-height: 1.4; }}
.btn-rakuten {{ background: #bf0000; color: #fff; }}
.btn-amazon {{ background: #ff9900; color: #111; }}
.footer {{ background: #2d3436; color: #dfe6e9; font-size: 12px; padding: 18px 14px; text-align: center; }}
.footer p {{ margin-bottom: 6px; }}
.footer-note {{ color: #b2bec3; }}
@media (min-width: 700px) {{
    .header h1 {{ font-size: 26px; }}
    .item-card {{ flex-direction: row; }}
    .item-img {{ width: 240px; flex-shrink: 0; }}
    .item-info {{ flex: 1; }}
    .btn-group {{ flex-direction: row; }}
    .btn {{ flex: 1; }}
}}
</style>
</head>
"""
    body_html = f"""
<body>
    <div class="pr-bar">
        <p class="pr-text">{PR_NOTICE}</p>
        <p class="pr-sub">このページの商品リンクを経由して購入されると、運営者に紹介料が支払われる場合があります。{html.escape(amazon_note)}</p>
    </div>
    <header class="header">
        <h1>{html.escape(h1)}</h1>
        <p class="last-updated">最終自動更新: {updated_str}（毎日朝7時ごろ自動更新）｜価格は取得時点のものです</p>
        <p class="site-note">楽天市場とAmazonの価格を毎日自動更新で比較しています。</p>
    </header>
    {nav_html_str}
    <div id="event-banners">{banners_html}</div>
    {tab_bar_html}
    <main>
        {sections_html}
    </main>
    <footer class="footer">
        <p>{PR_NOTICE}</p>
        <p>当サイトは楽天アフィリエイト・Amazonアソシエイト(もしもアフィリエイト経由)のプログラムに参加しています。{html.escape(amazon_note)}</p>
        <p>価格・在庫・ポイント倍率は常に変動します。最新の情報はリンク先の各ショップでご確認ください。商品画像・商品名は楽天市場の表示原文のまま掲載しています。</p>
        <p class="footer-note">※ふるさと納税はポイント付与の対象外です(2025年10月1日以降の制度)。</p>
    </footer>
    <script>
    const TAB_META = {tab_meta_json};
    function switchTab(catId, btn) {{
        document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
        if (btn) btn.classList.add('active');
        document.querySelectorAll('.category-section').forEach(sec => {{
            sec.style.display = (sec.id === 'sec-' + catId) ? 'block' : 'none';
        }});
        if (TAB_META[catId]) {{
            document.title = TAB_META[catId].title;
            const meta = document.querySelector('meta[name="description"]');
            if (meta) meta.setAttribute('content', TAB_META[catId].desc);
        }}
        window.scrollTo({{ top: 0, behavior: 'smooth' }});
    }}
    function applyFilter(sectionId, key, btn) {{
        const sec = document.getElementById('sec-' + sectionId);
        if (!sec) return;
        const cards = sec.querySelectorAll('.item-card');
        let shown = 0;
        cards.forEach(card => {{
            const price = card.dataset.price === '' ? null : parseInt(card.dataset.price, 10);
            const review = card.dataset.review === '' ? null : parseFloat(card.dataset.review);
            const postage = card.dataset.postage === '1';
            const point = card.dataset.point === '' ? null : parseFloat(card.dataset.point);
            let ok = true;
            if (key === 'postage') ok = postage;
            else if (key === 'price3000') ok = price !== null && price <= 3000;
            else if (key === 'price5000') ok = price !== null && price <= 5000;
            else if (key === 'review45') ok = review !== null && review >= 4.5;
            else if (key === 'point2') ok = point !== null && point >= 2;
            card.style.display = ok ? '' : 'none';
            if (ok) shown++;
        }});
        const countEl = document.getElementById('count-' + sectionId);
        if (countEl) countEl.textContent = '該当：' + shown + '件';
        const emptyEl = document.getElementById('empty-' + sectionId);
        if (emptyEl) emptyEl.style.display = shown === 0 ? 'block' : 'none';
        sec.querySelectorAll('.chip').forEach(c => c.classList.remove('active'));
        if (btn) btn.classList.add('active');
    }}
    function resetFilter(sectionId) {{
        const btn = document.querySelector('#sec-' + sectionId + ' .chip[data-filter="all"]');
        if (btn) btn.click();
    }}
    const EVENT_DATA = {events_json};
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
                if (!upcoming) {{
                    const pre = wrap.querySelector('[data-event="' + ev.key + '-upcoming"]');
                    if (pre) pre.remove();
                }}
                wrap.appendChild(el);
            }});
        }};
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
    return head_html + body_html


# ==========================================
# メイン処理
# ==========================================
def main():
    jst = datetime.timezone(datetime.timedelta(hours=9))
    now = datetime.datetime.now(jst)
    now_str = now.strftime("%Y-%m-%d %H:%M")

    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        all_data = {}
        # 既存5ジャンル + 新規3ジャンル(ふるさと納税は既存5ジャンルに含まれる)
        for cat in CATEGORIES + SEASONAL_KEYWORDS:
            try:
                items = scrape_rakuten_keyword(page, cat["keyword"], limit=15)
                print(f"[{now_str}] {cat['name']}: {len(items)}件取得")
                all_data[cat["id"]] = items
            except Exception as e:
                print(f"[{now_str}] {cat['name']} 取得失敗: {e}")
                all_data[cat["id"]] = []
        browser.close()

    events = detect_events(now)
    html_out = generate_html(all_data, now, events)
    with open("index.html", "w", encoding="utf-8") as f:
        f.write(html_out)

    # 季節特化ページ4件 (専用URL・専用SEO)
    for cat in SEASONAL_CATEGORIES:
        items = all_data.get(cat["id"], [])
        page_html = build_category_page(cat, items, now, events)
        out_dir = cat["slug"]
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as f:
            f.write(page_html)
        print(f"[{now_str}] 特化ページ生成: {out_dir}/index.html ({len(items)}件)")

    # sitemap.xml / robots.txt / featured.json (X自動投稿の元ネタ)
    with open("sitemap.xml", "w", encoding="utf-8") as f:
        f.write(build_sitemap_xml(now))
    with open("robots.txt", "w", encoding="utf-8") as f:
        f.write(build_robots_txt())
    with open("featured.json", "w", encoding="utf-8") as f:
        f.write(build_featured_json(all_data, now, events))

    print(f"[{now_str}] index.html, 特化ページ4件, sitemap.xml, robots.txt, featured.json を更新しました")


if __name__ == "__main__":
    main()
