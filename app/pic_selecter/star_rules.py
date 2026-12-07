"""Depth-mode star mapping, separately from the model's three-tier observation."""
import uuid

MAIN_ALT = "main_alt"
ORIGINAL_5 = "original_5"


def stars_for(prediction, mapping, *, alternate=False, five=False):
    if five:
        return prediction
    if mapping == MAIN_ALT:
        return (1, 2, 4)[prediction] if alternate else (1, 3, 5)[prediction]
    return prediction + (3 if mapping == "345" else 1)


def archive_buckets(config):
    mapping = config.get("star_mapping", "123")
    normal = (3, 4, 5) if mapping == "345" else (1, 2, 3, 4, 5) if mapping == MAIN_ALT else (1, 2, 3)
    return sorted({0, *normal, *([5] if config.get("rating_policy") == ORIGINAL_5 else [])})


def known_stars(originals):
    return any(type(value) is int and 1 <= value <= 5 for value in originals.values())


def original_record(path, originals):
    from .scoring_v42 import photo_id
    return dict(photo_id=photo_id(path), evaluation_id=uuid.uuid4().hex, rating_origin=ORIGINAL_5, stars=5,
                total_score=None, score_status="scored", status="final", review_required=False,
                original_stars=max((v for v in originals.values() if type(v) is int), default=0),
                original_ratings=dict(originals), reason="原有星级，按任务设置建议为 5 星；未调用 API。")


def valid_original(record):
    originals = record.get("original_ratings")
    return (record.get("rating_origin") == ORIGINAL_5 and record.get("score_status") == "scored"
            and record.get("review_required") is False and record.get("stars") == 5
            and bool(record.get("evaluation_id")) and isinstance(originals, dict) and known_stars(originals))


def rank_group(scores, ordered):
    """Update only the two original local candidates; keep unrelated API observations untouched."""
    from .scoring_ordinal import valid_record, FIVE_EXPERIMENTS

    if len(ordered) != 2 or ordered[0] == ordered[1]:
        return list(ordered)
    ordered = list(ordered)
    usable = [p for p in ordered if valid_record(scores.get(p))
              and scores[p].get("star_mapping") == MAIN_ALT
              and scores[p].get("experiment_id") not in FIVE_EXPERIMENTS]
    for rank, p in enumerate(ordered, 1):
        if p in scores:
            scores[p]["local_rank"] = rank
    if len(usable) != 2:
        for p in usable:
            scores[p]["stars"] = stars_for(scores[p]["ordinal_result"]["prediction"], MAIN_ALT)
            scores[p].pop("same_tier_alternate", None)
        return ordered
    ranked = sorted(ordered, key=lambda p: -scores[p]["ordinal_result"]["prediction"])
    tied = scores[ranked[0]]["ordinal_result"]["prediction"] == scores[ranked[1]]["ordinal_result"]["prediction"]
    for rank, p in enumerate(ranked):
        scores[p]["same_tier_alternate"] = bool(rank and tied)
        scores[p]["stars"] = stars_for(scores[p]["ordinal_result"]["prediction"], MAIN_ALT, alternate=bool(rank and tied))
    return ranked
