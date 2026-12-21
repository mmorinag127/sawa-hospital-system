"""Shared import suggestions and explicit, reviewable menu updates."""

import re
import unicodedata
from datetime import date, datetime
from zoneinfo import ZoneInfo

from src.models.menu import MenuMaster, MonthlyMenu, MonthlyMenuItem
from src.services.menu_vocabulary import GARNISH_SPLIT_RE
from .identity import _normalize_menu_unit_type

_SIDES = {
    "野菜春巻": (1.0, 10.0),
    "野菜春巻き": (1.0, 10.0),
    "竹輪の磯辺揚げ": (2.0, 20.0),
    "肉シュウマイ": (3.0, 30.0),
    "卵焼き": (2.0, 30.0),
    "玉子焼き": (2.0, 30.0),
}
_FISH = re.compile(
    "サバ|鯖|さば"
    "|カレイ|鰈|かれい|ヒラメ|平目|鮃|ひらめ"
    "|サワラ|鰆|さわら"
    "|(?<!ハー)ブリ(?!トー|オッシュ|ュレ)|鰤|(?<!あ)(?<!どん)(?<!たっ)ぶり(?!ー)"
    "|タラ(?!コ|バガニ|バ蟹|バかに|ゴン)|鱈|(?<!み)たら(?!こ(?!がね|うじ))|銀ダラ|銀だら|ギンダラ|ぎんだら|助宗|スケトウ|スケソウ|すけとう|すけそう"
    "|アジ(?!アン)|鯵|鰺|真あじ|(?<!味)あじ(?!わい|つけ|付|見|自慢|くらべ)"
    "|鮭|サケ|さけ(?!る)|シャケ|しゃけ|サーモン|トラウト|鱒|(?<!クリス)マス(?!タード|カルポーネ)|ニジマス|ぎんざけ|べにざけ|あきざけ"
    "|ホッケ|ほっけ|𩸽"
    "|鯛|(?:^|真|金目|赤|黒|白|花|連子|甘|桜|目|糸撚|塩|生|天然|国産|本|切身|切り身|骨取り|骨取|骨なし)たい(?!わん|ワン|料理|カレー|風|ふう|がい|りょう|へい)"
    "|(?<!メン)(?<!めん)(?<!ス)タイ(?!料理|カレー|風|ム(?!ニエル)|プ|ル|ガー(?!リック)|ヤ)|マダイ|まだい|真だい|キンメ|きんめ|金目|メダイ|めだい|レンコダイ|チダイ"
    "|サンマ|さんま|秋刀魚|イワシ|いわし|鰯|ニシン|にしん|鰊"
    "|カツオ|かつお|鰹|マグロ|まぐろ|鮪|カジキ|かじき|梶木"
    "|赤魚|あかうお|白身魚|しろみ魚|ヒラス|ひらす|ホキ(?!ッ)|ほき|メルルーサ|めるるーさ"
    "|メバル|めばる|眼張|カマス|かます|カサゴ|かさご"
    "|サヨリ|さより|トビウオ|とびうお|ムツ|むつ|シイラ|しいら|ボラ|ハタハタ"
    "|アナゴ|あなご|穴子|ウナギ|うなぎ|鰻|スズキ|すずき|鱸|マゴチ|まごち|イトヨリ"
    "|イサキ|いさき|タチウオ|たちうお|太刀魚|ホウボウ|ハモ|はも|鱧"
    "|フグ|ふぐ|河豚|アンコウ|あんこう|鮟鱇|オヒョウ|パンガシウス|ティラピア"
    "|ししゃも|シシャモ|柳葉魚|きびなご|キビナゴ|わかさぎ|ワカサギ|公魚"
    "|キンキ|ノドグロ|のどぐろ|鮎|アユ|魚(?!肉)"
)
_KATA_TO_HIRA = str.maketrans({chr(c): chr(c - 0x60) for c in range(0x30A1, 0x30F7)})


def _to_hira(text: str) -> str:
    return text.translate(_KATA_TO_HIRA)


_SAUCE_WORD_HIRA = (
    "(?:そーす|たれ|だれ|あん(?!こう)|餡|だし|出汁|出し|すーぷ|汁|つゆ|風味|ふうみ|ふれーばー"
    "|おいる|(?<!醤)油(?!淋)|どれっしんぐ|ぺーすと|ぱうだー|えきす"
    "|ぶいよん|こんそめ|ふぉんどぼー|ぐれーびー|ぐれいびー|でみぐらす|びねぐれっと|じゅれ|まりね液"
    "|しーずにんぐ|ふりかけ|ふり掛け|麻婆|まーぼー|(?:鶏|とり|豚|ぶた|牛|ぎゅう|魚|さかな)がら"
    "|(?<!薬)(?<!香)(?<!七)(?<!一)(?<!旨)味(?!噌|わ)"
    "|(?<!和)(?<!洋)(?<!中華)(?<!たい)(?<!韓国)(?<!いたりあ)(?<!ふらんす)(?<!すぺいん)"
    "(?<!めきしこ)(?<!いんど)(?<!四川)(?<!広東)(?<!北京)風)"
)
_SAUCE_WORD_HIRA_RE = re.compile(_SAUCE_WORD_HIRA)
_NON_FISH_CORE = (
    "鶏|チキン|トリ(?:肉|モモ|ムネ|ササミ|唐|カラ|天|南蛮|照|塩|焼|煮|団子|ツクネ|チリ|マヨ|カツ|ハム)|ヤキトリ"
    "|とり(?:肉|もも|むね|ささみ|唐|から|天|南蛮|照|塩|焼|煮|団子|つくね|チリ|マヨ|カツ|ハム)|やきとり|焼き鳥|焼鳥|鳥肉|鳥もも|鳥むね|鳥唐|鳥から"
    "|鴨|合鴨|かも南蛮|かも肉|(?<!河)豚(?!脂)|ぶた|ブタ|ポーク|牛(?!乳|蒡|脂)|ぎゅう(?!にゅう|ひ)|ビーフ|羊(?!羹)"
    "|ラム(?:肉|チョップ|ステーキ|カツ|ハンバーグ|ロースト|グリル|シチュー|カレー|ソテー|ジンギスカン)|(?<!梅)(?<!果)肉(?!厚|桂)"
    "|ハンバーグ|メンチ|コロッケ|オムレツ|(?<!魚)卵(?!黄|白|殻)|玉子|たまご|タマゴ"
    "|豆腐|(?<!すけ)とうふ|(?<!スケ)トウフ|厚揚げ|生揚げ|がんも|ガンモ|高野豆腐"
    "|餃子|ギョーザ|ギョウザ|ぎょうざ|シュウマイ|焼売|しゅうまい|春巻|はるまき"
    "|(?<!グラ)ハム|ソーセージ|ウインナー|ベーコン|つくね|ツクネ|ミート(?:ボール|ローフ|パイ|パティ|オムレツ|コロッケ)|ミンチ|(?<![ァ-ヴ])レバー"
    "|ささみ|ササミ|手羽|モモ肉|もも肉|ムネ肉|むね肉|豚ロース|牛ロース|ロースカツ|ロースハム|ローストビーフ|ローストポーク|ローストチキン|豚ヒレ|牛ヒレ|ヒレカツ|ヒレステーキ|ひれかつ|トンカツ|とんかつ"
    "|ロールキャベツ|ちくわ|竹輪|チクワ|はんぺん|ハンペン|さつま揚|薩摩揚|かまぼこ|蒲鉾|カニカマ"
    "|エビ(?!ス)|えび(?!す)|海老|(?<!フラ)(?<!ス)(?<!ハ)イカ(?:の|焼|煮|フライ|天|リング|団子|メンチ|チリ|炒め|ゲソ|げそ|飯|めし|しゅうまい|シュウマイ|$)|烏賊|(?<!す)いか(?:の|焼|煮|フライ|天|リング|団子|メンチ|チリ|炒め|$)"
    "|(?<!ピカ)タコ(?:焼|の|揚げ|唐|から|団子|ライス|フライ|天|炒め|煮|マリネ|$)|蛸|たこ(?:焼|の|揚げ|唐|から|団子|$)|ホタテ|ほたて|帆立|牡蠣|カキ(?:フライ|の|焼|鍋)|かき(?:フライ|の|焼|鍋)"
    "|スコッチエッグ|チャーシュー|ユーリンチー|バンバンジー|油淋鶏"
)
_NON_FISH = re.compile(_NON_FISH_CORE)
_NON_FISH_PREFIX = (
    "(?:味わい|あじわい|タラコ|たらこ|クリーム|メンタイ|めんたい|明太|あぶり|炙り"
    "|コチジャン|コチュジャン|魚肉|和風|洋風|中華|タイ風|韓国風"
    "|塩|しお|味噌|みそ|照り|照|てり|生姜|しょうが|梅|ねぎ|ネギ|チーズ|マヨ|カレー"
    "|トマト|バジル|ガーリック|ハーブ|レモン|バター|黒胡椒|こしょう|コショウ|マスタード"
    "|おろし|みぞれ|甘酢|甘辛|ピリ辛|旨塩|旨|特製|手作り|国産|若|合|もち|黒|白|赤"
    "|照り焼き|照り焼|照焼き|照焼|てりやき|唐揚げ|唐揚|から揚げ|からあげ|竜田"
    "|焼き|焼|蒸し|蒸|揚げ|揚|カツ|フライ|グリル|ロースト|スモーク|ボイル"
    "|煮込み|煮込|煮|ひと口|一口|ミニ|大判|厚切り|薄切り)"
)
_NON_FISH_SUFFIX = (
    "(?:の?(?:南蛮|なんばん|フィレ|カツ|フライ|唐揚げ|唐揚|から揚げ|からあげ|竜田揚げ|竜田揚|竜田"
    "|ソテー|ピカタ|ステーキ|グリル|ロースト|ムニエル|ポワレ|ボイル|スモーク"
    "|照り焼き|照り焼|照焼き|照焼|てりやき|塩焼き|塩焼|しお焼き|しお焼|味噌焼き|味噌焼|みそ焼き|みそ焼"
    "|生姜焼き|生姜焼|しょうが焼き|しょうが焼|西京焼き|西京焼"
    "|チーズ|マヨ|カレー|トマト|バジル|ガーリック|ハーブ|レモン|バター|マスタード|黒胡椒|こしょう|コショウ|山椒"
    "|ねぎ|ネギ|大根おろし|おろし|みぞれ|梅肉|梅|しそ|大葉|甘酢|ゆず|柚子|あぶり|炙り"
    "|蒸し|蒸|煮込み|煮込|煮|焼き|焼|やき|揚げ|揚|あげ|ボール|ロール|巻き|巻|団子|つくね|ツクネ"
    "|ハンバーグ|コロッケ|メンチ|オムレツ|ナゲット))"
)
_NON_FISH_FULL = re.compile(
    f"{_NON_FISH_PREFIX}{{0,4}}(?:{_NON_FISH_CORE})(?:の?(?:{_NON_FISH_CORE}))?{_NON_FISH_SUFFIX}{{0,5}}"
)
_FRIED_HIRA = re.compile(
    "ふらい|ふりったー|ふりっと|べにえ|天ぷら|天麩羅|天婦羅|てんぷら"
    "|かつ(?!お)|揚|竜田|たつた|油淋|ゆーりん|南蛮|なんばん|ぱん粉"
    "|(?:から|唐|す|素|いそべ|磯辺|ごま|胡麻|ころも|衣|あまず|甘酢|かれー|青のり)あげ"
    "|あげ(?:物|もの|煮|に|浸|びた|出|だし)"
)
_FISH_PREFIX = (
    "(?:銀|紅|秋|新|真|本|塩|生|焼き?|蒸し?|炙り|骨取り|骨取|骨なし|切身|切り身|子持ち|若|天然|国産"
    "|赤|白|黒|金目|目|花|連子|甘|桜|糸撚|カラス|アブラ|助宗|スケトウ|スケソウ|すけとう|すけそう|メ)"
)
_FISH_CORE = (
    "(?:サバ|鯖|さば|カレイ|鰈|かれい|ヒラメ|平目|鮃|ひらめ|サワラ|鰆|さわら"
    "|ブリ|鰤|ぶり|タラ|鱈|たら|ダラ|だら|アジ|鯵|鰺|あじ"
    "|鮭|サケ|さけ|ザケ|ざけ|シャケ|しゃけ|サーモン|トラウト|鱒|マス|ニジマス"
    "|ホッケ|ほっけ|𩸽|鯛|タイ|たい|マダイ|まだい|真だい|キンメ|きんめ|メダイ|めだい|レンコダイ|チダイ"
    "|サンマ|さんま|秋刀魚|イワシ|いわし|鰯|ニシン|にしん|鰊"
    "|カツオ|かつお|鰹|マグロ|まぐろ|鮪|カジキ|かじき|梶木"
    "|赤魚|あかうお|白身魚|しろみ魚|ヒラス|ひらす|ホキ|ほき|メルルーサ|めるるーさ"
    "|メバル|めばる|眼張|カマス|かます|カサゴ|かさご"
    "|サヨリ|さより|トビウオ|とびうお|ムツ|むつ|シイラ|しいら|ボラ|ハタハタ"
    "|アナゴ|あなご|穴子|ウナギ|うなぎ|鰻|スズキ|すずき|鱸|マゴチ|まごち|イトヨリ"
    "|イサキ|いさき|タチウオ|たちうお|太刀魚|ホウボウ|ハモ|はも|鱧"
    "|フグ|ふぐ|河豚|アンコウ|あんこう|鮟鱇|オヒョウ|パンガシウス|ティラピア"
    "|ししゃも|シシャモ|柳葉魚|きびなご|キビナゴ|わかさぎ|ワカサギ|公魚"
    "|キンキ|ノドグロ|のどぐろ|鮎|アユ|魚)"
)
_UNFRIED_SEASONING = (
    "(?:の|塩|しお|みそ|味噌|西京|さいきょう|照り|照|てり|幽庵|ゆうあん|柚子|ゆず|生姜|しょうが"
    "|梅肉|梅|うめ|醤油麹|塩麹|醤油|しょうゆ|白醤油|ポン酢|ぽん酢|ぽんず|バター|ガーリック|ハーブ|香草"
    "|チーズ|マヨネーズ|マヨ|酒|さけ|ホイル|大根おろし|おろし|大根|野菜|きのこ|キノコ"
    "|和風|中華|洋風|薬味|ねぎ|ネギ|葱|胡麻|ごま|ゴマ|山椒|みぞれ|霙|粕|かす|もろみ"
    "|カレー|トマト|バジル|レモン|オリーブオイル|オリーブ|ちゃんちゃん|チャンチャン|ちり"
    "|あら|かぶと|兜|治部|じぶ|姿|黄金|こがね|明太|めんたい|甘辛|甘露|麹|こうじ"
    "|漬け|漬|づけ)"
)
_UNFRIED_METHOD = (
    "(?:焼き浸し|焼きびたし|焼き|焼|やき|煮付け|煮付|につけ|煮込み|煮込|煮物|煮"
    "|蒸し物|蒸し|蒸|むし|ムニエル|ソテー|ポワレ|グリル|ロースト|アクアパッツァ"
    "|たたき|タタキ|干物|開き|漬け|漬|づけ)"
)
_UNFRIED_FISH_FULL = re.compile(
    f"{_FISH_PREFIX}{{0,3}}{_FISH_CORE}の?{_UNFRIED_SEASONING}{{0,5}}{_UNFRIED_METHOD}"
)


def _key(name):
    return "".join(unicodedata.normalize("NFKC", name or "").split())


def _garnish_main(name, category=None):
    key = _key(name)
    marker = GARNISH_SPLIT_RE.search(key)
    if (
        not marker
        or not marker.start()
        or (category and not _key(category).startswith("主"))
    ):
        return None
    return key[: marker.start()].rstrip("(") or None


def _classify_main(main: str | None):
    if not main:
        return None, None
    is_fish = bool(_FISH.search(main))
    is_non_fish = bool(_NON_FISH.search(main))
    if is_fish and is_non_fish:
        return None, "ambiguous_garnish_main"
    main_hira = _to_hira(main)
    if _SAUCE_WORD_HIRA_RE.search(main_hira):
        return (
            None,
            "unclassified_fish_cooking" if is_fish else "unclassified_garnish_main",
        )
    if is_fish:
        if _FRIED_HIRA.search(main_hira):
            return None, "fried_fish"
        if _UNFRIED_FISH_FULL.fullmatch(main):
            return ("cut", 1.0), None
        return None, "unclassified_fish_cooking"
    if is_non_fish and _NON_FISH_FULL.fullmatch(main):
        return ("count", 1.0), None
    # Fail closed on unclassified dishes so unknown fish names are never misclassified as 1個.
    return None, "unclassified_garnish_main"


def classify_garnish_main_dish(name, category=None):
    target, _ = _classify_main(_garnish_main(name, category))
    return target


def _decision(name, category, unit, qty):
    key = _key(name)
    unit_norm = _normalize_menu_unit_type(unit)
    if key in _SIDES:
        per, limit = _SIDES[key]
        if unit_norm not in (None, "g") and (
            unit_norm != "count" or qty not in (None, 1, per)
        ):
            return {}, "existing_count"
        return dict(
            unit_type="count",
            qty_per_serving=per,
            bag_max_qty=limit,
            bag_max_unit="count",
        ), None
    if key == "白身魚のフライ":
        return {}, "fried_fish"
    if (
        key in {"チキン南蛮", "焼きチキン南蛮", "鶏唐揚甘酢タレ"}
        and unit_norm not in (None, "g")
        and (unit_norm != "count" or qty != 1)
    ):
        return {}, "existing_count"
    main = _garnish_main(key, category)
    if not main:
        return {}, None
    target, reason = _classify_main(main)
    if reason:
        return {}, reason
    if not target:
        return {}, None
    if unit_norm not in (None, "g") and (unit_norm != target[0] or qty != 1):
        return {}, "existing_count"
    return dict(unit_type=target[0], qty_per_serving=target[1]), None


def piece_menu_patch(name, category=None, unit=None, qty=None):
    return _decision(name, category, unit, qty)[0]


def apply_piece_menu_updates(session, months, *, dry_run=True):
    current = datetime.now(ZoneInfo("Asia/Tokyo")).date().replace(day=1)
    months = {months} if isinstance(months, str) else set(months)
    if not months or any(
        not re.fullmatch(r"\d{4}-\d{2}", m) or date.fromisoformat(m + "-01") < current
        for m in months
    ):
        raise ValueError("current or future YYYY-MM required")
    report = {"dry_run": dry_run, "changes": [], "skipped_for_confirmation": []}
    masters = session.query(MenuMaster)
    items = (
        session.query(MonthlyMenuItem)
        .join(MonthlyMenu)
        .filter(
            MonthlyMenu.id.in_(months),
            (MonthlyMenuItem.facility_override == "")
            | MonthlyMenuItem.facility_override.is_(None),
        )
    )
    for query in (masters, items):
        for row in query if dry_run else query.with_for_update():
            if isinstance(row, MonthlyMenuItem):
                start = row.menu.month_start
                if start and start.strftime("%Y-%m") != row.monthly_menu_id:
                    raise ValueError(f"month mismatch: {row.monthly_menu_id}")
            patch, reason = _decision(
                row.name,
                row.category,
                row.unit_type,
                row.qty_per_serving,
            )
            identity = dict(table=row.__tablename__, id=row.id, name=row.name)
            if reason:
                report["skipped_for_confirmation"].append(
                    dict(**identity, reason=reason, qty=row.qty_per_serving)
                )
                continue
            changes = {k: v for k, v in patch.items() if getattr(row, k) != v}
            if changes:
                report["changes"].append(
                    dict(
                        **identity,
                        before={k: getattr(row, k) for k in changes},
                        after=changes,
                    )
                )
                if not dry_run:
                    for field, value in changes.items():
                        setattr(row, field, value)
    if not dry_run:
        session.flush()
    return report
