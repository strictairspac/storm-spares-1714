from collections import Counter

from .compatibility import Requirement, channels, code, count, decimal_mm


def evaluate(query, records, policy, context):
    request = Requirement.parse(query)
    exclusions = Counter()
    candidates = []
    for row in records:
        try:
            routes = channels(request, row, policy)
            if not routes:
                continue
            numbers = count(row["on_hand"], 0, 500), count(row["reserved"], 0, 500)
            held = row.get("hold")
            if type(held) is not bool or numbers[1] > numbers[0]:
                raise ValueError("坏库存")
            eta = count(row["delivery"].get(request.region, 10081), 0, 10081)
            thickness = decimal_mm(row["thickness"])
            certifications = set(map(code, row["drill_patterns"]))
            available = numbers[0] - numbers[1]
            if held:
                exclusions["pending_interlock"] += 1
            elif eta > request.need_by:
                exclusions["service_region_or_deadline"] += 1
            elif available < request.units:
                exclusions["stock"] += 1
            elif request.pattern not in certifications or count(row["grade"], 1, 5) < request.grade or thickness > request.maximum:
                exclusions["fit_or_rating"] += 1
            else:
                score = sum(policy["weights"][name] for name in routes)
                item = {"id": row["id"], "profile": row["profile"], "available": available,
                        "install_by": eta, "routes": routes, "inspection": row["report"], "stock_rev": row["version"]}
                candidates.append((-score, eta, code(row["id"]), item))
        except (KeyError, TypeError, ValueError):
            exclusions["source_quarantine"] += 1
    candidates.sort(key=lambda row: row[:-1])
    return {"items": [row[-1] for row in candidates[:policy["limit"]]], "excluded": dict(exclusions)}
