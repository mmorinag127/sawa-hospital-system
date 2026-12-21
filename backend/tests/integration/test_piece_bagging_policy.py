from datetime import date

import pytest

from src.db import SessionLocal
from src.models.menu import (
    MenuFacilityOverride,
    MenuMaster,
    MonthlyMenu,
    MonthlyMenuItem,
)
from src.services.menu.master_resolution import resolve_menu_defaults_in_session
from src.services.menu.parsing import _apply_rule_payloads_to_items
from src.services.menu.piece_bagging_policy import (
    apply_piece_menu_updates,
    piece_menu_patch,
)
from src.services.menu.reads import _readonly_monthly_items
from src.services.menu_name_normalization import _normalize_menu_name
from src.services.output import menu_projection, menu_sources
from src.services.output.bagging import build_bag_rows_for_materialization
from src.services.output.labels import _build_label_rows


@pytest.fixture
def session():
    with SessionLocal() as db:
        yield db
        db.rollback()


def master(name, **kwargs):
    return MenuMaster(
        id=name, name=name, normalized_name=_normalize_menu_name(name), **kwargs
    )


@pytest.mark.parametrize(
    "name,per,limit,total,chunks",
    [
        ("野菜春巻", 1, 10, 25, [10, 10, 5]),
        ("竹輪の磯辺揚げ", 2, 20, 25, [10, 10, 5]),
        ("肉ｼｭｳﾏｲ", 3, 30, 25, [10, 10, 5]),
        ("玉子焼き", 2, 30, 35, [15, 15, 5]),
    ],
)
def test_piece_bags_and_labels(session, monkeypatch, name, per, limit, total, chunks):
    session.add(master(name, **piece_menu_patch(name)))
    session.flush()
    monkeypatch.setattr(
        menu_sources,
        "_resolve_current_menu_defaults",
        lambda names, facility: resolve_menu_defaults_in_session(
            session, names, facility
        )[0],
    )
    for qty, expected in [(total, chunks), (4, [4])]:
        lines = menu_projection._apply_menu_master_defaults(
            [dict(menu_name=name, quantity=qty, date=date(2027, 1, 1), daypart="昼")],
            None,
        )
        assert lines[0]["menu_bag_max_qty"] == limit
        assert lines[0]["menu_bag_max_unit"] == "count"
        menu_projection._apply_bag_size_defaults(lines, [dict(unit="個", max_qty=100)])
        bags = build_bag_rows_for_materialization(
            {"id": "O"},
            order_lines=lines,
            configured_input={"facility": {}, "policy": {}},
        )
        assert [b["quantity"] for b in bags] == expected
        labels, _, _ = _build_label_rows(bags, {}, None)
        assert sorted(
            (r[""], r["内容量"]) for r in labels for _ in range(r["発行枚数"])
        ) == sorted((f"{n}人前", f"{n * per}個") for n in expected)


def test_scoped_month_wins_then_facility_then_month(session):
    session.add_all([MonthlyMenu(id="2099-01"), master("A")])
    session.flush()
    session.add(
        MenuFacilityOverride(
            id="override",
            menu_master_id="A",
            facility_id="F",
            unit_type="count",
            qty_per_serving=2,
            bag_max_qty=20,
            bag_max_unit="count",
            temp_type="hot",
        )
    )
    item = MonthlyMenuItem(
        id="monthly",
        monthly_menu_id="2099-01",
        name="A",
        menu_master_id="A",
        unit_type="g",
        qty_per_serving=50,
        bag_max_qty=500,
        bag_max_unit="g",
        temp_type="cold",
    )
    session.add(item)
    session.flush()
    for scope, expected in [
        (None, ("count", 2, 20, "count", "hot")),
        ("F", ("g", 50, 500, "g", "cold")),
    ]:
        item.facility_override = scope
        session.flush()
        result = _readonly_monthly_items(session, "2099-01", [item], [], "F")[0]
        assert (
            tuple(
                result[k]
                for k in (
                    "unit_type",
                    "qty_per_serving",
                    "bag_max_qty",
                    "bag_max_unit",
                    "temp_type",
                )
            )
            == expected
        )


def test_preview_apply_and_hold(session):
    held = [
        "チキン南蛮",
        "焼きチキン南蛮",
        "鶏唐揚甘酢タレ",
        "豆腐ﾊﾝﾊﾞｰｸﾞ 添)おろしｿｰｽ",
        "チキン南蛮(添え)タルタル",
        "鶏唐揚甘酢タレ 添)野菜",
    ]
    session.add_all([master(n, unit_type="count", qty_per_serving=2) for n in held])
    session.add_all(
        [
            master("白身魚のフライ"),
            master("卵焼き"),
            MonthlyMenu(id="2099-02"),
            MonthlyMenu(id="2000-01"),
        ]
    )
    session.flush()
    for month in ("2099-02", "2000-01"):
        session.add(MonthlyMenuItem(id=month, monthly_menu_id=month, name="野菜春巻き"))
    session.flush()
    preview = apply_piece_menu_updates(session, ["2099-02"])
    assert {r["name"] for r in preview["skipped_for_confirmation"]} == set(
        held + ["白身魚のフライ"]
    )
    assert len(preview["changes"]) == 2
    assert session.get(MenuMaster, "卵焼き").unit_type is None
    assert (
        apply_piece_menu_updates(session, ["2099-02"], dry_run=False)["changes"]
        == preview["changes"]
    )
    second_run = apply_piece_menu_updates(session, ["2099-02"], dry_run=False)
    assert not second_run["changes"]
    assert {r["name"] for r in second_run["skipped_for_confirmation"]} == set(
        held + ["白身魚のフライ"]
    )
    assert session.get(MonthlyMenuItem, "2000-01").unit_type is None
    assert session.get(MonthlyMenuItem, "2099-02").bag_max_qty == 10
    assert all(session.get(MenuMaster, n).qty_per_serving == 2 for n in held)
    assert session.get(MenuMaster, "白身魚のフライ").unit_type is None
    with pytest.raises(ValueError):
        apply_piece_menu_updates(session, ["2000-01"], dry_run=False)


def test_base_held_cut_qty_is_recorded(session):
    held_cut = ["チキン南蛮", "焼きチキン南蛮", "鶏唐揚甘酢タレ", "野菜春巻き"]
    session.add_all(
        [master(n, unit_type="cut", qty_per_serving=2) for n in held_cut]
        + [master("野菜春巻", unit_type="cut", qty_per_serving=None)]
    )
    session.flush()
    report = apply_piece_menu_updates(session, ["2099-02"])
    assert report["changes"] == []
    assert {r["name"]: r["reason"] for r in report["skipped_for_confirmation"]} == {
        **{n: "existing_count" for n in held_cut},
        "野菜春巻": "existing_count",
    }
    applied = apply_piece_menu_updates(session, ["2099-02"], dry_run=False)
    assert applied["changes"] == []
    assert all(
        (session.get(MenuMaster, n).unit_type, session.get(MenuMaster, n).qty_per_serving)
        == ("cut", 2)
        for n in held_cut
    )
    assert (
        session.get(MenuMaster, "野菜春巻").unit_type,
        session.get(MenuMaster, "野菜春巻").qty_per_serving,
    ) == ("cut", None)


def test_base_held_none_qty_is_recorded(session):
    cases = [
        ("チキン南蛮", "count", None),
        ("焼きチキン南蛮", "cut", None),
        ("鶏唐揚甘酢タレ", "cut", 1),
    ]
    session.add_all(
        [master(n, unit_type=u, qty_per_serving=q) for n, u, q in cases]
    )
    session.flush()
    report = apply_piece_menu_updates(session, ["2099-02"])
    assert report["changes"] == []
    assert {r["name"]: r["reason"] for r in report["skipped_for_confirmation"]} == {
        n: "existing_count" for n, _, _ in cases
    }
    applied = apply_piece_menu_updates(session, ["2099-02"], dry_run=False)
    assert applied["changes"] == []
    assert all(
        (session.get(MenuMaster, n).unit_type, session.get(MenuMaster, n).qty_per_serving)
        == (u, q)
        for n, u, q in cases
    )


def test_garnish_main_unit_and_none_qty_conflicts_are_held(session):
    held_cases = [
        ("鯖の塩焼き（添え）", "count", None),
        ("サバの塩焼き（添え）", "count", 1),
        ("鮭の塩焼き（添え）", "cut", None),
        ("鶏のピカタ（添え）", "cut", None),
        ("チキンフィレ（添え）", "cut", 1),
        ("味わいハンバーグ（添え）", "count", None),
        ("タラバター焼き（添え）", "本", 1),
    ]
    noop_cases = [
        ("サワラの煮付け（添え）", "cut", 1),
        ("油淋鶏（添え）", "count", 1),
    ]
    all_cases = held_cases + noop_cases
    session.add_all(
        [master(n, unit_type=u, qty_per_serving=q) for n, u, q in all_cases]
    )
    session.flush()
    report = apply_piece_menu_updates(session, ["2099-02"])
    assert report["changes"] == []
    assert {r["name"]: r["reason"] for r in report["skipped_for_confirmation"]} == {
        n: "existing_count" for n, _, _ in held_cases
    }
    applied = apply_piece_menu_updates(session, ["2099-02"], dry_run=False)
    assert applied["changes"] == []
    assert all(
        (session.get(MenuMaster, n).unit_type, session.get(MenuMaster, n).qty_per_serving)
        == (u, q)
        for n, u, q in all_cases
    )


@pytest.mark.parametrize(
    "name,unit",
    [
        ("サバの塩焼き(添え)野菜", "cut"),
        ("鯖の塩焼き（添え）", "cut"),
        ("鰆の西京焼き 添)菜の花", "cut"),
        ("鰤の照り焼き 添)花酢レンコン", "cut"),
        ("さばの味噌煮 添)ほうれん草", "cut"),
        ("鮭の塩焼き(添え)", "cut"),
        ("鱈のムニエル 添)レモン", "cut"),
        ("鯛の煮付け 添)ごぼう", "cut"),
        ("たいの煮付け（添え）", "cut"),
        ("真だいの塩焼き 添)菜の花", "cut"),
        ("銀ひらすの照り焼き 添)青菜", "cut"),
        ("チキン南蛮 添)ソース", "count"),
        ("味わいハンバーグ 添)温野菜", "count"),
        ("鶏のマスタード焼き 添)ブロッコリー", "count"),
        ("タラコクリームコロッケ 添)キャベツ", "count"),
        ("メンタイコロッケ（添え）", "count"),
        ("めんたいコロッケ 添)キャベツ", "count"),
        ("あぶりチキン 添)野菜", "count"),
        ("チキンフィレ（添え）", "count"),
        ("コチジャン鶏 添)野菜", "count"),
        ("魚肉ソーセージソテー 添)野菜", "count"),
        ("タイ風チキン 添)野菜", "count"),
        ("サワラの梅肉焼き（添え）", "cut"),
        ("かつおのたたき 添)薬味", "cut"),
        ("赤魚の粕漬け焼き（添え）", "cut"),
        ("カレイの味噌焼き 添)小松菜", "cut"),
        ("サワラの煮付け 添)小松菜", "cut"),
        ("ブリの照焼き 添)花酢レンコン", "cut"),
        ("鶏のピカタ（添え）", "count"),
        ("あじわいハンバーグ（添え）", "count"),
        ("鮭の醤油焼き（添え）", "cut"),
        ("あんこうの煮付け（添え）", "cut"),
        ("アンコウの煮付け（添え）", "cut"),
        ("油淋鶏（添え）", "count"),
        ("あじみそ焼き（添え）", "cut"),
        ("あじしお焼き（添え）", "cut"),
        ("タラバター焼き（添え）", "cut"),
        ("たらしお焼き（添え）", "cut"),
        ("タイムニエル（添え）", "cut"),
        ("あじさいきょう焼き（添え）", "cut"),
        ("たらこがね焼き（添え）", "cut"),
        ("たらこうじ焼き（添え）", "cut"),
        ("タイガーリック焼き（添え）", "cut"),
        ("サワラムニエル（添え）", "cut"),
        ("タラムニエル（添え）", "cut"),
        ("カレイカレー焼き（添え）", "cut"),
        ("河豚の塩焼き（添え）", "cut"),
    ],
)
def test_import_suggestion(name, unit):
    item = _apply_rule_payloads_to_items(
        [dict(name=name, category="主菜")], [dict(rule_type="global", unit_type="g")]
    )[0]
    assert (item["unit_type"], item["qty_per_serving"]) == (unit, 1)
    assert not piece_menu_patch("白身魚のフライ(添え)野菜")
    assert not piece_menu_patch("サバの竜田揚げ 添)大根おろし")
    assert not piece_menu_patch("鯖のからあげ 添)レモン")
    assert not piece_menu_patch("鯖の素揚げ（添え）")
    assert not piece_menu_patch("あじの素揚げ（添え）")
    assert not piece_menu_patch("アジのてんぷら（添え）")
    assert not piece_menu_patch("タラのフリッター（添え）")
    assert not piece_menu_patch("まぐろかつ（添え）")
    assert not piece_menu_patch("鯖の天婦羅（添え）")
    assert not piece_menu_patch("アジの南蛮漬け（添え）")
    assert not piece_menu_patch("鯖の揚げ煮（添え）")
    assert not piece_menu_patch("鯖のパコラ（添え）")
    assert not piece_menu_patch("鯖のパコラあんかけ（添え）")
    assert not piece_menu_patch("鯖の謎調理焼き（添え）")
    assert not piece_menu_patch("あじピカタ（添え）")
    assert not piece_menu_patch("たいピカタ（添え）")
    assert not piece_menu_patch("ピカタ（添え）")
    assert not piece_menu_patch("トリュフソースのピカタ（添え）")
    assert not piece_menu_patch("牛乳ソースのピカタ（添え）")
    assert not piece_menu_patch("ガラムマサラのピカタ（添え）")
    assert not piece_menu_patch("ハーブフレーバーのピカタ（添え）")
    assert not piece_menu_patch("ミートソースのピカタ（添え）")
    assert not piece_menu_patch("イカスミソースのピカタ（添え）")
    assert not piece_menu_patch("エビソースのピカタ（添え）")
    assert not piece_menu_patch("エビソースピカタ（添え）")
    assert not piece_menu_patch("ベーコンソースのピカタ（添え）")
    assert not piece_menu_patch("鶏ガラスープの焼き物（添え）")
    assert not piece_menu_patch("ホタテだし風味のソテー（添え）")
    assert not piece_menu_patch("鮭ソースのチキンピカタ（添え）")
    assert not piece_menu_patch("鮭ソースのソテー（添え）")
    assert not piece_menu_patch("鮭ソースソテー（添え）")
    assert not piece_menu_patch("かつおだし煮（添え）")
    assert not piece_menu_patch("鶏肉ソースソテー（添え）")
    assert not piece_menu_patch("鶏のガラソースソテー（添え）")
    assert not piece_menu_patch("豚肉だし煮（添え）")
    assert not piece_menu_patch("豚肉ダシ煮（添え）")
    assert not piece_menu_patch("豚肉出し煮（添え）")
    assert not piece_menu_patch("鶏ガラ煮（添え）")
    assert not piece_menu_patch("カツオダシ煮（添え）")
    assert not piece_menu_patch("エビアンカケピカタ（添え）")
    assert not piece_menu_patch("鯖のふらい（添え）")
    assert not piece_menu_patch("麻婆茄子（添え）")
    assert not piece_menu_patch("マーボー茄子（添え）")
    assert not piece_menu_patch("麻婆豆腐（添え）")
    assert not piece_menu_patch("フライカボチャ（添え）")
    assert not piece_menu_patch("ピカタコショウ焼き（添え）")
    assert not piece_menu_patch("えびすかぼちゃ（添え）")
    assert not piece_menu_patch("エビ味ピカタ（添え）")
    assert not piece_menu_patch("エビ風ピカタ（添え）")
    assert not piece_menu_patch("鮭風ソテー（添え）")
    assert not piece_menu_patch("鮭のトマトソースソテー（添え）")
    assert not piece_menu_patch("鮭（添え）")
    assert not piece_menu_patch("サバ(添え)野菜")
    assert not piece_menu_patch("カツオ 添)薬味")
    assert not piece_menu_patch("鶏だしの鮭塩焼き（添え）")
    assert not piece_menu_patch("エビソースのチキンピカタ（添え）")
    assert not piece_menu_patch("トマトソースの鮭ソテー（添え）")
    assert not piece_menu_patch("サバの塩焼き 添)大根おろし", unit="cut", qty=2)
    assert not piece_menu_patch("季節の焼き物 添)青菜")
    assert not piece_menu_patch("本日のソテー（添え）")
    assert not piece_menu_patch("鮭のクリームグラタン（添え）")
    assert not piece_menu_patch("鮭の豆腐ハンバーグ（添え）")
    assert not piece_menu_patch("ししゃもと鶏肉（添え）")
    assert not piece_menu_patch("未知の魚と鶏肉（添え）")
    assert not piece_menu_patch("どじょうハンバーグ（添え）")
    assert not piece_menu_patch("鯖の塩焼き（添え）", unit="count", qty=None)
    assert not piece_menu_patch("鯖の塩焼き（添え）", unit="count", qty=1)
    assert not piece_menu_patch("鯖の塩焼き（添え）", unit="cut", qty=None)
    assert not piece_menu_patch("鶏のピカタ（添え）", unit="cut", qty=None)
    assert not piece_menu_patch("鶏のピカタ（添え）", unit="cut", qty=1)
    assert not piece_menu_patch("鶏のピカタ（添え）", unit="count", qty=None)


def test_unclassified_garnish_main_fails_closed(session):
    for unknown_name in (
        "季節の焼き物 添)青菜",
        "本日のソテー（添え）",
        "ピカタ（添え）",
        "トリュフソースのピカタ（添え）",
        "牛乳ソースのピカタ（添え）",
        "ガラムマサラのピカタ（添え）",
        "ハーブフレーバーのピカタ（添え）",
        "ミートソースのピカタ（添え）",
        "イカスミソースのピカタ（添え）",
        "エビソースのピカタ（添え）",
        "エビソースピカタ（添え）",
        "ベーコンソースのピカタ（添え）",
        "鶏ガラスープの焼き物（添え）",
        "ホタテだし風味のソテー（添え）",
        "鮭ソースのチキンピカタ（添え）",
        "鮭ソースのソテー（添え）",
        "鮭ソースソテー（添え）",
        "かつおだし煮（添え）",
        "鶏肉ソースソテー（添え）",
        "鶏のガラソースソテー（添え）",
        "豚肉だし煮（添え）",
        "豚肉ダシ煮（添え）",
        "豚肉出し煮（添え）",
        "鶏ガラ煮（添え）",
        "カツオダシ煮（添え）",
        "エビアンカケピカタ（添え）",
        "鯖のふらい（添え）",
        "麻婆茄子（添え）",
        "マーボー茄子（添え）",
        "麻婆豆腐（添え）",
        "フライカボチャ（添え）",
        "ピカタコショウ焼き（添え）",
        "えびすかぼちゃ（添え）",
        "エビ味ピカタ（添え）",
        "エビ風ピカタ（添え）",
        "鮭風ソテー（添え）",
        "鮭のトマトソースソテー（添え）",
        "鮭（添え）",
        "サバ(添え)野菜",
        "カツオ 添)薬味",
        "鶏だしの鮭塩焼き（添え）",
        "エビソースのチキンピカタ（添え）",
        "トマトソースの鮭ソテー（添え）",
        "鮭の豆腐ハンバーグ（添え）",
        "鮭のクリームグラタン（添え）",
        "あじピカタ（添え）",
        "たいピカタ（添え）",
        "鯖のパコラ（添え）",
        "鯖のパコラあんかけ（添え）",
        "鯖の謎調理焼き（添え）",
        "ししゃもと鶏肉（添え）",
        "未知の魚と鶏肉（添え）",
        "どじょうハンバーグ（添え）",
    ):
        session.add(master(unknown_name))
    session.flush()
    report = apply_piece_menu_updates(session, ["2099-03"])
    reasons = {r["name"]: r["reason"] for r in report["skipped_for_confirmation"]}
    assert reasons["季節の焼き物 添)青菜"] == "unclassified_garnish_main"
    assert reasons["本日のソテー（添え）"] == "unclassified_garnish_main"
    assert reasons["ピカタ（添え）"] == "unclassified_garnish_main"
    assert reasons["トリュフソースのピカタ（添え）"] == "unclassified_garnish_main"
    assert reasons["牛乳ソースのピカタ（添え）"] == "unclassified_garnish_main"
    assert reasons["ガラムマサラのピカタ（添え）"] == "unclassified_garnish_main"
    assert reasons["ハーブフレーバーのピカタ（添え）"] == "unclassified_garnish_main"
    assert reasons["ミートソースのピカタ（添え）"] == "unclassified_garnish_main"
    assert reasons["イカスミソースのピカタ（添え）"] == "unclassified_garnish_main"
    assert reasons["エビソースのピカタ（添え）"] == "unclassified_garnish_main"
    assert reasons["エビソースピカタ（添え）"] == "unclassified_garnish_main"
    assert reasons["ベーコンソースのピカタ（添え）"] == "unclassified_garnish_main"
    assert reasons["鶏ガラスープの焼き物（添え）"] == "unclassified_garnish_main"
    assert reasons["ホタテだし風味のソテー（添え）"] == "unclassified_garnish_main"
    assert reasons["鮭ソースのチキンピカタ（添え）"] == "ambiguous_garnish_main"
    assert reasons["鮭ソースのソテー（添え）"] == "unclassified_fish_cooking"
    assert reasons["鮭ソースソテー（添え）"] == "unclassified_fish_cooking"
    assert reasons["かつおだし煮（添え）"] == "unclassified_fish_cooking"
    assert reasons["鶏肉ソースソテー（添え）"] == "unclassified_garnish_main"
    assert reasons["鶏のガラソースソテー（添え）"] == "unclassified_garnish_main"
    assert reasons["豚肉だし煮（添え）"] == "unclassified_garnish_main"
    assert reasons["豚肉ダシ煮（添え）"] == "unclassified_garnish_main"
    assert reasons["豚肉出し煮（添え）"] == "unclassified_garnish_main"
    assert reasons["鶏ガラ煮（添え）"] == "unclassified_garnish_main"
    assert reasons["カツオダシ煮（添え）"] == "unclassified_fish_cooking"
    assert reasons["エビアンカケピカタ（添え）"] == "unclassified_garnish_main"
    assert reasons["鯖のふらい（添え）"] == "fried_fish"
    assert reasons["麻婆茄子（添え）"] == "unclassified_garnish_main"
    assert reasons["マーボー茄子（添え）"] == "unclassified_garnish_main"
    assert reasons["麻婆豆腐（添え）"] == "unclassified_garnish_main"
    assert reasons["フライカボチャ（添え）"] == "unclassified_garnish_main"
    assert reasons["ピカタコショウ焼き（添え）"] == "unclassified_garnish_main"
    assert reasons["えびすかぼちゃ（添え）"] == "unclassified_garnish_main"
    assert reasons["エビ味ピカタ（添え）"] == "unclassified_garnish_main"
    assert reasons["エビ風ピカタ（添え）"] == "unclassified_garnish_main"
    assert reasons["鮭風ソテー（添え）"] == "unclassified_fish_cooking"
    assert reasons["鮭のトマトソースソテー（添え）"] == "unclassified_fish_cooking"
    assert reasons["鮭（添え）"] == "unclassified_fish_cooking"
    assert reasons["サバ(添え)野菜"] == "unclassified_fish_cooking"
    assert reasons["カツオ 添)薬味"] == "unclassified_fish_cooking"
    assert reasons["鶏だしの鮭塩焼き（添え）"] == "ambiguous_garnish_main"
    assert reasons["エビソースのチキンピカタ（添え）"] == "unclassified_garnish_main"
    assert reasons["トマトソースの鮭ソテー（添え）"] == "unclassified_fish_cooking"
    assert reasons["鮭の豆腐ハンバーグ（添え）"] == "ambiguous_garnish_main"
    assert reasons["鮭のクリームグラタン（添え）"] == "unclassified_fish_cooking"
    assert reasons["あじピカタ（添え）"] == "unclassified_fish_cooking"
    assert reasons["たいピカタ（添え）"] == "unclassified_fish_cooking"
    assert reasons["鯖のパコラ（添え）"] == "unclassified_fish_cooking"
    assert reasons["鯖のパコラあんかけ（添え）"] == "unclassified_fish_cooking"
    assert reasons["鯖の謎調理焼き（添え）"] == "unclassified_fish_cooking"
    assert reasons["ししゃもと鶏肉（添え）"] == "ambiguous_garnish_main"
    assert reasons["未知の魚と鶏肉（添え）"] == "ambiguous_garnish_main"
    assert reasons["どじょうハンバーグ（添え）"] == "unclassified_garnish_main"
    assert not any(c["name"] in reasons for c in report["changes"])
    applied = apply_piece_menu_updates(session, ["2099-03"], dry_run=False)
    assert not any(c["name"] in reasons for c in applied["changes"])
    for unknown_name in reasons:
        assert session.get(MenuMaster, unknown_name).unit_type is None


def test_limit_unit_fallback_and_line_precedence(monkeypatch):
    from src.services.output.bagging import _max_servings_for_bag

    monkeypatch.setattr(
        menu_sources,
        "_resolve_current_menu_defaults",
        lambda *_: {"A": dict(unit_type="count", qty_per_serving=2, bag_max_qty=20)},
    )
    lines = menu_projection._apply_menu_master_defaults(
        [
            dict(menu_name="A", menu_unit_type="個"),
            dict(menu_name="A", menu_bag_max_qty=6, menu_bag_max_unit="個"),
            dict(menu_name="A", menu_unit_type="g"),
        ],
        None,
    )
    assert lines[0]["menu_bag_max_unit"] == "count"
    assert [_max_servings_for_bag(line) for line in lines] == [10, 3, None]
