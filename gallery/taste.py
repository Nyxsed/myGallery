"""Профиль по тегам: что выделяет образцы на фоне всей галереи.

Образцы — картинки с 4–5 звёздами (профиль вкуса) или картинки коллекции (предложения
в неё). Считается по индексу эффективных тегов из памяти сервера: в нём только картинки
обычной галереи, поэтому исключения из выдачи действуют и здесь. Чистые функции без базы.
"""

import math
from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field

from gallery.clouds import TagIndex

Pair = tuple[str, str]  # (имя, категория)
TagCounts = Mapping[Pair, int]  # сколько картинок галереи имеют тег

LIKE_WEIGHTS = {4: 1.0, 5: 2.0}  # звёзды → вес картинки в профиле вкуса
MIN_LIKED = 3  # с меньшим числом любимых профиль вкуса не строится
MIN_MEMBERS = 2  # то же для предложений в коллекцию
TAG_MIN_IMAGES = 2  # тег из одной картинки — случайность
MIN_LIFT = 1.3  # «заметно чаще, чем во всей галерее»
MAX_LIFT = 20.0  # дальше перевес не растёт: иначе всё решали бы самые редкие теги
SMOOTHING = 3.0  # столько «средних» картинок добавляется к образцам
TOP_MATCHES = 10  # в оценку входят лучшие совпадения: много тегов — не преимущество
SUGGEST_MIN_MATCHES = 2
SUGGEST_LIMIT = 500
_IGNORED = ("rating",)


@dataclass(frozen=True)
class ProfileTag:
    name: str
    category: str
    images: int  # у скольких образцов есть тег
    share: float  # доля образцов с тегом
    base_share: float  # доля картинок галереи с тегом
    weight: float

    @property
    def ratio(self) -> float:
        """Во сколько раз тег встречается у образцов чаще, чем в галерее."""
        return self.share / self.base_share


@dataclass(frozen=True)
class Profile:
    size: int  # сколько образцов
    tags: dict[Pair, ProfileTag] = field(default_factory=dict)

    def ranked(self) -> list[ProfileTag]:
        return sorted(self.tags.values(), key=lambda t: (-t.weight, t.name))


def liked_weights(stars: Mapping[int, int], index: TagIndex) -> dict[int, float]:
    return {i: LIKE_WEIGHTS[s] for i, s in stars.items() if s in LIKE_WEIGHTS and i in index}


def build_profile(
    index: TagIndex, counts: TagCounts, samples: Mapping[int, float], minimum: int
) -> Profile:
    """samples: image_id → вес. Меньше minimum образцов — профиль пустой."""
    found = {i: w for i, w in samples.items() if i in index}
    if len(found) < minimum:
        return Profile(len(found))
    images: Counter[Pair] = Counter()
    weighted: Counter[Pair] = Counter()
    for image_id, weight in found.items():
        for pair in index[image_id]:
            images[pair] += 1
            weighted[pair] += weight
    total = sum(found.values())
    tags = {}
    for pair, number in images.items():
        if number < TAG_MIN_IMAGES or pair[1] in _IGNORED:
            continue
        base = counts[pair] / len(index)
        lift = (weighted[pair] + SMOOTHING * base) / (total + SMOOTHING) / base
        if lift < MIN_LIFT:
            continue
        strength = math.sqrt(weighted[pair] / total) * math.log(min(lift, MAX_LIFT))
        tags[pair] = ProfileTag(*pair, number, number / len(found), base, strength)
    return Profile(len(found), tags)


def matched_tags(profile: Profile, pairs: Collection[Pair]) -> list[ProfileTag]:
    """Теги картинки из профиля, от самых весомых."""
    found = [profile.tags[pair] for pair in pairs if pair in profile.tags]
    return sorted(found, key=lambda t: (-t.weight, t.name))


def score(profile: Profile, pairs: Collection[Pair]) -> float:
    weights = sorted((profile.tags[p].weight for p in pairs if p in profile.tags), reverse=True)
    return sum(weights[:TOP_MATCHES])


def scores(profile: Profile, index: TagIndex) -> dict[int, float]:
    """image_id → оценка совпадения; картинки без совпадений не входят."""
    if not profile.tags:
        return {}
    result = {image_id: score(profile, pairs) for image_id, pairs in index.items()}
    return {image_id: value for image_id, value in result.items() if value > 0}


def suggestions(profile: Profile, index: TagIndex, members: Collection[int]) -> dict[int, float]:
    """Что ещё может подойти в коллекцию: не из неё и не меньше двух общих тегов."""
    if not profile.tags:
        return {}
    result = {}
    for image_id, pairs in index.items():
        if image_id in members:
            continue
        if sum(1 for pair in pairs if pair in profile.tags) >= SUGGEST_MIN_MATCHES:
            result[image_id] = score(profile, pairs)
    return result
