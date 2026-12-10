from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re


def code(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9-]{2,20}", value):
        raise ValueError("型号、库区或供应批编号无效")
    return value.upper()


def count(value, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError("数量或分钟超出范围")
    return value


def decimal_mm(value):
    if type(value) not in (int, float, str) or len(str(value)) > 14:
        raise ValueError("厚度需为毫米数值")
    try:
        number = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError("厚度无法识别") from error
    if not number.is_finite() or not 0 < number <= 100:
        raise ValueError("厚度越界")
    return number


@dataclass(frozen=True)
class Requirement:
    profile: str
    pattern: str
    grade: int
    maximum: Decimal
    units: int
    region: str
    need_by: int

    @classmethod
    def parse(cls, query):
        return cls(code(query.get("profile")), code(query.get("pattern")), count(query.get("grade"), 1, 5),
                   decimal_mm(query.get("max_thickness")), count(query.get("units"), 1, 100),
                   code(query.get("region")), count(query.get("need_by"), 0, 10080))


def channels(req, row, policy):
    stock_profile = code(row["profile"])
    by_exact = stock_profile == req.profile
    by_adapter = req.profile in policy["adapters"].get(stock_profile, [])
    by_inspection = req.pattern in row.get("approved_patterns", [])
    if not (by_exact or by_adapter or by_inspection):
        return []
    return [name for name, used in (("manufacturer_profile", by_exact), ("adapter_registry", by_adapter),
                                     ("inspection_report", by_inspection)) if used]
