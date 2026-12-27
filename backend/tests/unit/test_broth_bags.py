import pytest
from src.services.output.bagging import _split_bags_by_max, _BROTH_MENUS
from src.services.output.labels import _label_payload_jp

BAG = dict(facility="FAC00014", menu_name="かぶと平天の煮物", menu_unit_type="g",
           menu_qty_per_serving=70, menu_bag_max_qty=1500, quantity=100)


@pytest.mark.parametrize("facility", ["FAC00004", "FAC00014"])
def test_broth_capacity_and_food_only_label(facility):
    assert len(_BROTH_MENUS) == 33
    for name in _BROTH_MENUS:
        bags = _split_bags_by_max([dict(BAG, facility=facility, menu_name=name)])
        assert [b["quantity"] for b in bags] == [16] * 6 + [4]
        assert "1120" in str(_label_payload_jp(bags[0])["内容量"])
        assert "280" in str(_label_payload_jp(bags[-1])["内容量"])


@pytest.mark.parametrize("change", [dict(facility="FAC00001"), dict(menu_name="対象外"),
                                    dict(bag_type="condiment"), dict(menu_unit_type="個")])
def test_other_bags(change):
    assert _split_bags_by_max([{**BAG, **change}])[0]["quantity"] == 21


def test_exact_capacity():
    bags = _split_bags_by_max([dict(BAG, menu_qty_per_serving=80, quantity=16)])
    assert [b["quantity"] for b in bags] == [15, 1]
