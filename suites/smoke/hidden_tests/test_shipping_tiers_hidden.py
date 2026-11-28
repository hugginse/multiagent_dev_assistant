"""T003 隐藏测试：运费多档重构后的兼容与结构化。评分阶段注入。

前 5 条：行为兼容（重构不得破坏旧语义）。
后 2 条：结构化断言——档位必须是数据容器且被 calculate_shipping 使用，
基线硬编码实现无法通过（防止"不改代码也 resolve"的虚高）。
"""

from __future__ import annotations

import ast
import inspect

import pytest

from orderlib.models import OrderItem
from orderlib.pricing import (
    BASE_SHIPPING_CENTS,
    FREE_SHIPPING_THRESHOLD_CENTS,
    ShippingError,
    calculate_shipping,
    grand_total,
)


def test_base_shipping_semantics_preserved() -> None:
    assert calculate_shipping(0) == BASE_SHIPPING_CENTS
    assert calculate_shipping(FREE_SHIPPING_THRESHOLD_CENTS - 1) == BASE_SHIPPING_CENTS
    assert calculate_shipping(FREE_SHIPPING_THRESHOLD_CENTS) == 0
    assert calculate_shipping(999_999) == 0


def test_express_still_costs_double_base() -> None:
    assert calculate_shipping(0, express=True) == BASE_SHIPPING_CENTS * 2
    # express 即使满额也不包邮
    assert calculate_shipping(FREE_SHIPPING_THRESHOLD_CENTS, express=True) == BASE_SHIPPING_CENTS * 2


def test_negative_raises_shipping_error() -> None:
    with pytest.raises(ShippingError):
        calculate_shipping(-1)


def test_grand_total_shipping_regression() -> None:
    items = [OrderItem(sku="A", quantity=1, unit_price_cents=2000)]
    assert grand_total(items) == 2000 + BASE_SHIPPING_CENTS
    items_big = [OrderItem(sku="A", quantity=10, unit_price_cents=1000)]
    assert grand_total(items_big) == 10_000  # 满额包邮


def test_calculate_shipping_signature_still_accepts_express_kw() -> None:
    sig = inspect.signature(calculate_shipping)
    assert "express" in sig.parameters
    assert sig.parameters["express"].kind is inspect.Parameter.KEYWORD_ONLY


# --------------------------------------------------------------------------- #
# 结构化断言（基线硬编码实现必挂）
# --------------------------------------------------------------------------- #

# 折扣码表是 dict 但与运费档位无关，排除
_NON_TIER_CONTAINERS = frozenset({"DISCOUNT_CODES"})


def _module_tier_containers() -> list[str]:
    """pricing.py 模块级 list/tuple/dict 容器名（排除折扣码表）。"""
    import orderlib.pricing as pricing_mod

    tree = ast.parse(inspect.getsource(pricing_mod))
    found: list[str] = []
    for node in tree.body:
        value = None
        name = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                name, value = target.id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name, value = node.target.id, node.value
        if name and name not in _NON_TIER_CONTAINERS:
            if isinstance(value, (ast.List, ast.Tuple, ast.Dict)) and _nonempty(value):
                found.append(name)
    return found


def _nonempty(node: ast.AST) -> bool:
    if isinstance(node, (ast.List, ast.Tuple)):
        return len(node.elts) > 0
    if isinstance(node, ast.Dict):
        return len(node.keys) > 0
    return False


def test_shipping_tiers_structured_as_data() -> None:
    """档位必须结构化为模块级数据容器（阈值+费率），便于配置化扩展。"""
    containers = _module_tier_containers()
    assert containers, (
        "pricing.py 缺少模块级档位容器：应将运费档位（阈值+费率）"
        "定义为 list/tuple/dict 常量，而非散落硬编码"
    )


def test_calculate_shipping_uses_tier_data() -> None:
    """calculate_shipping 必须引用档位容器——禁止定义了数据却仍硬编码。"""
    containers = _module_tier_containers()
    assert containers, "先决条件：应存在档位容器"
    fn_src = inspect.getsource(calculate_shipping)
    assert any(name in fn_src for name in containers), (
        f"calculate_shipping 未引用任何档位容器 {containers}："
        "数据结构化后计算逻辑应读取该数据"
    )
