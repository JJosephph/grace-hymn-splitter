from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from statistics import median
from typing import Any

from PIL import Image, ImageOps

from .staff_layout import _binary, _components


class AutoLayoutError(ValueError):
    """Raised when a score image cannot be split automatically."""


def _safe_stem(path: Path) -> str:
    stem = re.sub(r"[\\/:*?\"<>|]+", "-", path.stem).strip(" .-")
    return stem or "未命名诗歌"


def _split_title(stem: str) -> tuple[str, str]:
    match = re.match(r"^\s*(\d{1,4})[\s._-]+(.+?)\s*$", stem)
    if match:
        return match.group(1), match.group(2).strip()
    match = re.match(r"^\s*(\d{1,4})(.+?)\s*$", stem)
    if match:
        return match.group(1), match.group(2).strip()
    return "", stem


def _separate_color_layers(
    image: Image.Image,
) -> tuple[Image.Image, Image.Image, bool]:
    """Separate colored notation from dark lyric text when a scan uses color."""
    gray = image.convert("L")
    hsv = image.convert("HSV")
    saturation = hsv.getchannel("S")
    colored = saturation.point(lambda pixel: 255 if pixel >= 45 else 0)
    colored_pixels = colored.histogram()[255]
    if colored_pixels < image.width * image.height * 0.003:
        return gray, gray, False

    white = Image.new("L", image.size, 255)
    lyric_gray = Image.composite(white, gray, colored)
    note_gray = Image.composite(gray, white, colored)
    return lyric_gray, note_gray, True


def _row_counts(gray: Image.Image, threshold: int = 185) -> list[int]:
    """Return dark-pixel counts for each scan line."""
    width, height = gray.size
    margin = max(8, int(width * 0.035))
    left = margin
    right = max(left + 1, width - margin)
    pixels = gray.load()
    counts: list[int] = []
    for y in range(height):
        count = 0
        for x in range(left, right):
            if pixels[x, y] < threshold:
                count += 1
        counts.append(count)
    return counts


def _find_runs(
    counts: list[int],
    *,
    min_ink: int,
    merge_gap: int = 7,
) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    start: int | None = None
    last_active = -1
    for y, count in enumerate(counts):
        active = count >= min_ink
        if active:
            if start is None:
                start = y
            last_active = y
        elif start is not None and y - last_active > merge_gap:
            runs.append((start, last_active))
            start = None
    if start is not None:
        runs.append((start, last_active))
    return runs


def _split_tall_lyric_runs(
    gray: Image.Image,
    runs: list[tuple[int, int]],
    *,
    image_width: int,
) -> list[tuple[int, int]]:
    """Split tightly spaced lyric blocks into individual text rows."""
    counts = _row_counts(gray)
    split_runs: list[tuple[int, int]] = []
    for start, end in runs:
        height = end - start + 1
        if height < 86:
            split_runs.append((start, end))
            continue

        values = counts[start : end + 1]
        threshold = max(14, int(image_width * 0.014))
        valley_candidates = [
            (start + offset, value)
            for offset, value in enumerate(values)
            if 18 <= offset <= height - 18 and value <= threshold
        ]
        if not valley_candidates:
            split_runs.append((start, end))
            continue

        # Collapse adjacent low rows into one valley, then keep the deepest
        # valleys while preserving their vertical order.
        valleys: list[tuple[int, int]] = []
        for position, value in valley_candidates:
            if valleys and position - valleys[-1][0] <= 4:
                if value < valleys[-1][1]:
                    valleys[-1] = (position, value)
            else:
                valleys.append((position, value))

        boundaries: list[int] = []
        for position, _ in valleys:
            if not boundaries or position - boundaries[-1] >= 18:
                boundaries.append(position)
        if not boundaries:
            split_runs.append((start, end))
            continue

        parts: list[tuple[int, int]] = []
        part_start = start
        for boundary in boundaries:
            if boundary - part_start + 1 >= 18:
                parts.append((part_start, boundary - 1))
                part_start = boundary
        if end - part_start + 1 >= 18:
            parts.append((part_start, end))

        if len(parts) >= 2:
            split_runs.extend(parts)
        else:
            split_runs.append((start, end))
    return split_runs


def _measure_run(
    gray: Image.Image,
    run: tuple[int, int],
    threshold: int = 185,
) -> dict[str, Any]:
    top, bottom = run
    height = bottom - top + 1
    width = gray.width
    crop = gray.crop((0, top, width, bottom + 1))
    pixels = crop.load()
    ink_columns = 0
    tall_columns = 0
    max_vertical = 0
    left = width
    right = 0

    for x in range(width):
        column_ink = 0
        longest = 0
        current = 0
        for y in range(height):
            if pixels[x, y] < threshold:
                column_ink += 1
                current += 1
                if current > longest:
                    longest = current
            else:
                current = 0
        if column_ink:
            ink_columns += 1
            if x < left:
                left = x
            if x > right:
                right = x
        if longest > max_vertical:
            max_vertical = longest
        if height >= 24 and longest >= max(12, int(height * 0.68)):
            tall_columns += 1

    return {
        "top": top,
        "bottom": bottom,
        "height": height,
        "ink_columns": ink_columns,
        "coverage": ink_columns / max(1, width),
        "span_ratio": max(0, right - left + 1) / max(1, width),
        "left": left if left < width else 0,
        "right": right,
        "max_vertical": max_vertical,
        "max_vertical_ratio": max_vertical / max(1, height),
        "tall_columns": tall_columns,
    }


def _looks_like_note_run(metrics: dict[str, Any], image_width: int) -> bool:
    height = int(metrics["height"])
    if height < 20:
        return False
    tall_columns = int(metrics["tall_columns"])
    ratio = float(metrics["max_vertical_ratio"])
    # Bar lines are the most stable visual difference between a numbered
    # staff and the Chinese lyric line underneath it.
    barline_threshold = max(3, int(image_width / 420))
    if tall_columns >= barline_threshold and ratio >= 0.7:
        return True
    return tall_columns >= max(6, int(image_width / 240)) and ratio >= 0.58


def _looks_like_lyric_run(metrics: dict[str, Any]) -> bool:
    height = int(metrics["height"])
    if not 30 <= height <= 125:
        return False
    # Numbered notation rows are much airier than the Chinese lyric lines:
    # their dark pixels occupy a smaller fraction of the scan width.
    if float(metrics["coverage"]) < 0.28:
        return False
    if float(metrics["coverage"]) > 0.78:
        return False
    if int(metrics["ink_columns"]) < 40:
        return False
    return True


def _looks_like_sparse_lyric_run(
    metrics: dict[str, Any],
    *,
    image_width: int,
) -> bool:
    """Recognize a short final lyric line with lighter ink coverage."""
    height = int(metrics["height"])
    if not 38 <= height <= 95:
        return False
    coverage = float(metrics["coverage"])
    if not 0.20 <= coverage < 0.30:
        return False
    if float(metrics["span_ratio"]) < 0.55:
        return False
    return int(metrics["ink_columns"]) >= max(180, int(image_width * 0.20))


def _range_matches_stronger_lyric_band(
    note_range: tuple[int, int],
    candidate: dict[str, Any],
    lyric_runs: list[dict[str, Any]],
) -> bool:
    """Reject a staff band mistakenly treated as a lyric candidate."""
    note_top, note_bottom = note_range
    candidate_tall = int(candidate["tall_columns"])
    for item in lyric_runs:
        if abs(int(item["top"]) - note_top) > 12:
            continue
        if abs(int(item["bottom"]) - note_bottom) > 12:
            continue
        if int(item["tall_columns"]) >= max(12, int(candidate_tall * 1.2)):
            return True
    return False


def _group_lyric_runs(
    runs: list[dict[str, Any]],
    *,
    image_width: int,
    note_runs: list[dict[str, Any]] | None = None,
) -> list[list[dict[str, Any]]]:
    lyric_runs = [
        item
        for item in runs
        if _looks_like_lyric_run(item)
    ]
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for item in lyric_runs:
        if not current:
            current = [item]
            continue
        previous = current[-1]
        gap = int(item["top"]) - int(previous["bottom"])
        previous_height = int(previous["height"])
        current_height = int(item["height"])
        similar = 0.52 <= current_height / max(1, previous_height) <= 1.9
        separated_by_staff = False
        if note_runs:
            gap_start = int(previous["bottom"])
            gap_end = int(item["top"])
            separated_by_staff = any(
                int(note["bottom"]) >= gap_start - 8
                and int(note["top"]) <= gap_end + 8
                and (
                    _looks_like_note_run(note, image_width)
                    or (
                        int(note["height"]) >= 20
                        and float(note["span_ratio"]) >= 0.35
                    )
                )
                for note in note_runs
            )
        if gap <= 75 and similar and not separated_by_staff:
            current.append(item)
        else:
            if len(current) >= 2:
                groups.extend(_split_mixed_group(current))
            current = [item]
    if len(current) >= 2:
        groups.extend(_split_mixed_group(current))
    return [group for group in groups if len(group) >= 2]


def _split_mixed_group(group: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Split lyric bands when a staff run touches the next lyric line."""
    if len(group) < 2:
        return [group]
    split_indices: list[int] = []
    for index in range(1, len(group)):
        lookahead = group[index + 1 : index + 5]
        if not lookahead:
            continue
        coverages = sorted(float(item["coverage"]) for item in lookahead)
        heights = sorted(int(item["height"]) for item in lookahead)
        median_coverage = coverages[len(coverages) // 2]
        median_height = heights[len(heights) // 2]
        current = group[index]
        coverage = float(current["coverage"])
        height = int(current["height"])
        if (
            coverage <= median_coverage * 0.78
            or height >= median_height * 1.12
        ):
            split_indices.append(index)

    if not split_indices:
        return [_drop_leading_staff_run(group)]

    parts: list[list[dict[str, Any]]] = []
    start = 0
    for index in split_indices:
        if index > start:
            parts.append(group[start:index])
        start = index
    parts.append(group[start:])
    return [_drop_leading_staff_run(part) for part in parts if part]


def _drop_leading_staff_run(group: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove a dense staff run that touched the first lyric line.

    Some scans have a staff whose bar line reaches the first lyric row, so
    the projection merges both into one band. The following lyric rows are
    much denser than the merged band; that contrast gives us a safe cleanup.
    """
    cleaned = list(group)

    def looks_like_staff_edge(
        edge: dict[str, Any],
        neighbor: dict[str, Any],
    ) -> bool:
        edge_tall = int(edge["tall_columns"])
        neighbor_tall = int(neighbor["tall_columns"])
        if edge_tall > max(12, int(neighbor_tall * 0.36)):
            return False
        edge_coverage = float(edge["coverage"])
        neighbor_coverage = float(neighbor["coverage"])
        edge_height = int(edge["height"])
        neighbor_height = int(neighbor["height"])
        return (
            edge_coverage <= neighbor_coverage * 0.93
            or edge_height >= neighbor_height * 1.12
        )

    while len(cleaned) >= 2:
        first = cleaned[0]
        following = cleaned[1]
        if looks_like_staff_edge(first, following):
            cleaned = cleaned[1:]
            continue
        break

    while len(cleaned) >= 2:
        last = cleaned[-1]
        previous = cleaned[-2]
        if looks_like_staff_edge(last, previous):
            cleaned = cleaned[:-1]
            continue
        break

    if len(cleaned) < 2:
        return cleaned
    rest = cleaned[1:]
    rest_coverages = sorted(float(item["coverage"]) for item in rest)
    rest_heights = sorted(int(item["height"]) for item in rest)
    middle = len(rest) // 2
    median_coverage = rest_coverages[middle]
    median_height = rest_heights[middle]
    first = cleaned[0]
    first_coverage = float(first["coverage"])
    first_height = int(first["height"])
    coverage_drop = first_coverage < median_coverage * 0.76
    height_growth = first_height > median_height * 1.08
    if coverage_drop or height_growth:
        return rest
    return cleaned


def _merge_note_runs(
    runs: list[dict[str, Any]],
    *,
    lyric_top: int,
    lower_bound: int,
    image_width: int,
) -> tuple[int, int] | None:
    candidates: list[dict[str, Any]] = []
    for item in runs:
        top = int(item["top"])
        bottom = int(item["bottom"])
        if top >= lyric_top:
            continue
        if bottom < lower_bound:
            continue
        if top < lyric_top - 260:
            continue
        candidates.append(item)

    if not candidates:
        return None

    # Use the staff immediately above the lyric line. Choosing the nearest
    # run prevents the previous lyric line from being included in the next
    # chorus crop, which caused duplicated text in multi-system songs.
    note_like = [
        item
        for item in candidates
        if _looks_like_note_run(item, image_width)
    ]
    if not note_like:
        note_like = [
            item
            for item in candidates
            if int(item["height"]) >= 20 and float(item["span_ratio"]) >= 0.25
        ]
    if not note_like:
        note_like = candidates

    anchor = min(
        note_like,
        key=lambda item: (
            max(0, lyric_top - int(item["bottom"])),
            -int(item["top"]),
            -float(item["span_ratio"]),
            -int(item["height"]),
        ),
    )
    selected = [anchor]
    anchor_top = int(anchor["top"])
    anchor_bottom = int(anchor["bottom"])
    for item in note_like:
        if item is anchor:
            continue
        top = int(item["top"])
        bottom = int(item["bottom"])
        gap = min(abs(anchor_top - bottom), abs(top - anchor_bottom))
        if gap <= 18:
            selected.append(item)

    top = min(int(item["top"]) for item in selected)
    bottom = max(int(item["bottom"]) for item in selected)
    return top, min(bottom, lyric_top - 2)


def _find_double_bar_split(
    gray: Image.Image,
    note_run: dict[str, Any],
    *,
    image_width: int,
) -> int | None:
    """Find the center of a double bar inside a numbered staff."""
    top = int(note_run["top"])
    bottom = int(note_run["bottom"])
    height = bottom - top + 1
    if height < 24:
        return None

    crop = gray.crop((0, top, image_width, bottom + 1))
    pixels = crop.load()
    columns: list[int] = []
    for x in range(image_width):
        longest = 0
        current = 0
        for y in range(height):
            if pixels[x, y] < 185:
                current += 1
                longest = max(longest, current)
            else:
                current = 0
        if longest >= height * 0.58:
            columns.append(x)

    clusters: list[list[int]] = []
    for x in columns:
        if clusters and x - clusters[-1][-1] <= 3:
            clusters[-1].append(x)
        else:
            clusters.append([x])
    centers = [
        (sum(cluster) / len(cluster), len(cluster))
        for cluster in clusters
        if len(cluster) >= 2
    ]
    pairs: list[tuple[float, float, float]] = []
    for index in range(len(centers) - 1):
        first, first_width = centers[index]
        second, second_width = centers[index + 1]
        gap = second - first
        if 8 <= gap <= 36:
            pairs.append((first_width + second_width, first, second))
    if not pairs:
        return None

    _, first, second = max(pairs)
    return int((first + second) / 2)


def _find_gap_split(
    gray: Image.Image,
    row: dict[str, Any],
    *,
    image_width: int,
) -> int | None:
    """Find the widest meaningful gap between two lyric phrases."""
    top = max(0, int(row["top"]) - 3)
    bottom = min(gray.height, int(row["bottom"]) + 4)
    if bottom <= top:
        return None

    crop = gray.crop((0, top, image_width, bottom))
    pixels = crop.load()
    ink_columns = [
        any(pixels[x, y] < 185 for y in range(crop.height))
        for x in range(image_width)
    ]

    ink_positions = [x for x, has_ink in enumerate(ink_columns) if has_ink]
    if len(ink_positions) < 2:
        return None

    minimum_gap = max(60, int(image_width * 0.075))
    maximum_gap = int(image_width * 0.42)
    gaps: list[tuple[int, int, int]] = []
    for first, second in zip(ink_positions, ink_positions[1:]):
        gap = second - first - 1
        if minimum_gap <= gap <= maximum_gap:
            gaps.append((gap, first, second))
    if not gaps:
        return None

    gap, first, second = max(gaps)
    split_x = int((first + second) / 2)
    if not (image_width * 0.10 <= split_x <= image_width * 0.90):
        return None
    if first < image_width * 0.06 or image_width - second < image_width * 0.10:
        return None
    return split_x


def _ink_ratio(
    gray: Image.Image,
    box: tuple[int, int, int, int],
    *,
    threshold: int = 185,
) -> float:
    """Return the fraction of dark pixels in a crop."""
    left, top, right, bottom = box
    if right <= left or bottom <= top:
        return 0.0
    crop = gray.crop(box)
    pixels = crop.load()
    dark = 0
    for y in range(crop.height):
        for x in range(crop.width):
            if pixels[x, y] < threshold:
                dark += 1
    return dark / max(1, crop.width * crop.height)


def _looks_like_staff_anchor(
    run: dict[str, Any],
    *,
    image_width: int,
) -> bool:
    height = int(run["height"])
    span_ratio = float(run["span_ratio"])
    coverage = float(run["coverage"])
    tall_columns = int(run["tall_columns"])
    return (
        25 <= height <= 125
        and span_ratio >= 0.55
        and coverage >= 0.20
        and (
            tall_columns >= max(12, int(image_width * 0.008))
            or coverage >= 0.38
        )
    )


def _looks_like_tail_staff(
    run: dict[str, Any],
    *,
    image_width: int,
) -> bool:
    """Recognize a chorus staff, including a short final phrase."""
    height = int(run["height"])
    span_ratio = float(run["span_ratio"])
    coverage = float(run["coverage"])
    tall_columns = int(run["tall_columns"])
    max_vertical_ratio = float(run.get("max_vertical_ratio", 0.0))
    return (
        36 <= height <= 150
        and span_ratio >= 0.38
        and coverage >= 0.20
        and (
            tall_columns >= max(10, int(image_width * 0.008))
            or max_vertical_ratio >= 0.72
        )
    )


def _find_shared_verse_chorus_split(
    note_gray: Image.Image,
    lyric_gray: Image.Image,
    note_runs: list[dict[str, Any]],
    lyric_runs: list[dict[str, Any]],
    *,
    min_rows: int,
    last_main_bottom: int,
    image_height: int,
    image_width: int,
) -> tuple[dict[str, Any], int, list[dict[str, Any]]] | None:
    """Find a final staff shared by the last verse line and the chorus.

    A common hymn-book layout puts the final verse ending and the first
    chorus phrase on the same staff, separated by a double bar. In that
    case the final verse page must use the left side and the chorus page
    must start from the right side.
    """
    candidates = sorted(
        (
            item
            for item in note_runs
            if int(item["top"]) > last_main_bottom + 20
            and int(item["top"]) < last_main_bottom + 720
            and int(item["height"]) >= 20
            and float(item["span_ratio"]) >= 0.50
            and (
                float(item["coverage"]) >= 0.30
                or _looks_like_note_run(item, image_width)
            )
        ),
        key=lambda item: int(item["top"]),
    )
    for note_run in candidates:
        split_x = _find_double_bar_split(
            note_gray,
            note_run,
            image_width=image_width,
        )
        note_bottom = int(note_run["bottom"])
        next_staff_top: int | None = None
        for later_staff in sorted(note_runs, key=lambda item: int(item["top"])):
            if int(later_staff["top"]) <= note_bottom + 20:
                continue
            if not _looks_like_staff_anchor(
                later_staff,
                image_width=image_width,
            ):
                continue
            if any(
                int(later_lyric["top"]) > int(later_staff["bottom"]) + 10
                and int(later_lyric["top"]) - int(later_staff["bottom"]) <= 170
                and 24 <= int(later_lyric["height"]) <= 140
                and float(later_lyric["span_ratio"]) >= 0.45
                and float(later_lyric["coverage"]) >= 0.18
                for later_lyric in lyric_runs
            ):
                next_staff_top = int(later_staff["top"])
                break

        rows = sorted(
            (
                item
                for item in lyric_runs
                if int(item["top"]) >= note_bottom - 8
                and int(item["top"]) <= note_bottom + 260
                and (
                    next_staff_top is None
                    or int(item["top"]) < next_staff_top - 6
                )
                and 24 <= int(item["height"]) <= 120
                and float(item["span_ratio"]) >= 0.15
            ),
            key=lambda item: int(item["top"]),
        )
        if len(rows) < min_rows:
            continue

        first_row = rows[0]
        if split_x is None:
            split_x = _find_gap_split(
                lyric_gray,
                first_row,
                image_width=image_width,
            )
        if split_x is None or not (image_width * 0.10 <= split_x <= image_width * 0.90):
            continue

        row_top = max(0, int(first_row["top"]) - 3)
        row_bottom = min(image_height, int(first_row["bottom"]) + 4)
        left_ink = _ink_ratio(
            lyric_gray,
            (0, row_top, split_x, row_bottom),
        )
        right_ink = _ink_ratio(
            lyric_gray,
            (split_x, row_top, image_width, row_bottom),
        )
        # Both sides must contain real lyric ink. This rejects a final
        # ordinary double bar at the end of a staff, where the right side
        # is mostly whitespace.
        if left_ink < 0.025 or right_ink < 0.025:
            continue

        verse_only_rows = [
            item
            for item in rows[1:]
            if float(item["span_ratio"]) <= 0.35
            and float(item["coverage"]) >= 0.08
        ]
        if not verse_only_rows:
            # A shared verse/chorus staff must be followed by verse rows that
            # occupy only the left side. A normal full-width chorus does not.
            continue

        return note_run, split_x, rows
    return None


def _make_page_label(width: int, header_bottom: int) -> dict[str, Any]:
    font_size = max(30, min(58, int(width / 58)))
    return {
        "enabled": True,
        "position": [max(80, int(width * 0.88)), max(50, int(header_bottom * 0.78))],
        "compact_position": [max(80, int(width * 0.93)), max(34, font_size)],
        "compact_anchor": "rm",
        "font": "C:/Windows/Fonts/msyhbd.ttc",
        "font_size": font_size,
        "compact_font_size": max(28, int(font_size * 0.82)),
        "color": [45, 45, 45],
        "anchor": "rm",
    }


def _choose_page_label_position(
    image: Image.Image,
    header_bottom: int,
    *,
    font_size: int,
) -> list[int]:
    """Pick the emptiest right-edge band of the header for the verse label."""
    gray = image.convert("L")
    width = gray.width
    label_height = int(font_size * 1.6)
    label_width = int(font_size * 3.4)
    margin = max(16, int(width * 0.03))
    best: tuple[float, list[int]] | None = None
    for edge_left in (False, True):
        edge = margin if edge_left else width - margin
        for ratio in (0.10, 0.28, 0.45, 0.62, 0.78):
            center = int(header_bottom * ratio)
            top = max(0, center - label_height // 2)
            bottom = min(header_bottom, center + label_height // 2)
            if bottom - top < label_height * 0.6:
                continue
            if edge_left:
                box = (margin, top, min(width, margin + label_width), bottom)
            else:
                box = (max(0, edge - label_width), top, edge, bottom)
            ink = _ink_ratio(gray, box)
            if best is None or ink < best[0]:
                best = (ink, [edge, center])
    return best[1] if best is not None else [width - margin, int(header_bottom * 0.78)]


def _page_label_anchor(position: list[int], width: int) -> str:
    return "lm" if position[0] < width // 2 else "rm"


def _positioned_page_label(
    image: Image.Image,
    width: int,
    header_bottom: int,
) -> dict[str, Any]:
    label = _make_page_label(width, header_bottom)
    position = _choose_page_label_position(
        image,
        header_bottom,
        font_size=int(label["font_size"]),
    )
    label["position"] = position
    label["anchor"] = _page_label_anchor(position, width)
    return label


def _find_content_cutoff(
    runs: list[dict[str, Any]],
    *,
    start_y: int,
    image_width: int,
) -> int | None:
    """Find a thin full-width rule that separates the song from prose notes."""
    for item in runs:
        top = int(item["top"])
        height = int(item["height"])
        if top <= start_y + 20:
            continue
        if height > 24:
            continue
        if float(item["coverage"]) < 0.75:
            continue
        if float(item["span_ratio"]) < 0.8:
            continue
        return top
    return None


def _build_tail_chorus_blocks(
    runs: list[dict[str, Any]],
    *,
    start_y: int,
    image_width: int,
    image_height: int,
) -> list[dict[str, Any]]:
    """Pair remaining staff and lyric bands into chorus blocks."""
    tail = sorted(
        (
            item
            for item in runs
            if int(item["top"]) > start_y + 20
        ),
        key=lambda item: int(item["top"]),
    )
    blocks: list[dict[str, Any]] = []
    index = 0
    while index < len(tail):
        staff = tail[index]
        if not _looks_like_tail_staff(
            staff,
            image_width=image_width,
        ):
            index += 1
            continue

        lyric_index = index + 1
        while (
            lyric_index < len(tail)
            and int(tail[lyric_index]["top"]) - int(staff["bottom"]) <= 170
        ):
            lyric = tail[lyric_index]
            lyric_height = int(lyric["height"])
            if (
                20 <= lyric_height <= 140
                and lyric_height <= max(48, int(int(staff["height"]) * 1.10))
                and float(lyric["span_ratio"]) >= 0.12
                and float(lyric["coverage"]) >= 0.12
            ):
                note_top = max(0, int(staff["top"]) - 12)
                note_bottom = min(
                    image_height,
                    int(lyric["top"]) - 2,
                    int(staff["bottom"]) + 8,
                )
                if note_bottom - note_top >= 24:
                    blocks.append(
                        {
                            "note_crop": [0, note_top, image_width, note_bottom],
                            "lyric_rows": [
                                [
                                    max(0, int(lyric["top"]) - 3),
                                    min(
                                        image_height,
                                        int(lyric["bottom"]) + 4,
                                    ),
                                ]
                            ],
                        }
                    )
                    index = lyric_index + 1
                    break
            lyric_index += 1
        else:
            index += 1

    return blocks


def _partition_verse_groups(
    groups: list[list[dict[str, Any]]],
    *,
    first_count: int,
) -> tuple[list[list[dict[str, Any]]], list[list[dict[str, Any]]]]:
    """Split repeated verse systems from chorus groups at the tail."""
    full_group_indices = [
        index for index, group in enumerate(groups) if len(group) == first_count
    ]
    if not full_group_indices:
        raise AutoLayoutError("没有识别到完整的主歌段落。")

    first_full_group = full_group_indices[0]
    last_full_group = full_group_indices[-1]
    # Keep irregular lyric groups between the first and last full verse
    # systems. A short group in the middle is often a projection split
    # artifact, not the start of a chorus; treating it as a chorus used to
    # turn the final verse into a false chorus page.
    main_groups = groups[first_full_group : last_full_group + 1]
    remaining = groups[last_full_group + 1 :]
    return main_groups, remaining


def _aligned_barlines(boxes: list[list[int]], width: int) -> list[tuple[int, int]]:
    """Find numbered-score rows with several long, aligned barlines."""
    groups: list[list[list[int]]] = []
    for box in sorted(boxes, key=lambda box: box[1]):
        left, top, right, bottom, area = box
        bar_height = bottom - top + 1
        bar_width = right - left + 1
        if not width * 0.035 <= bar_height <= width * 0.09:
            continue
        if bar_width > bar_height * 0.16 or area < bar_width * bar_height * 0.58:
            continue
        if groups:
            reference = groups[-1][0]
            tolerance = max(3, round(bar_height * 0.10))
            if abs(top - reference[1]) <= tolerance and abs(bottom - reference[3]) <= tolerance:
                groups[-1].append(box)
                continue
        groups.append([box])
    return [
        (min(box[1] for box in group), max(box[3] for box in group))
        for group in groups
        if len(group) >= 3
        and max(box[2] for box in group) - min(box[0] for box in group) >= width * 0.45
    ]


def _split_short_verse_ending(
    gray: Image.Image,
    note: list[int],
    rows: list[list[int]],
) -> int | None:
    """Find the space before a chorus printed only alongside the first verse."""
    _, note_top, width, _ = note
    lyric_height = rows[0][1] - rows[0][0]
    ink = gray.point(lambda pixel: 255 if pixel < 185 else 0)
    bounds = [ink.crop((0, top, width, bottom)).getbbox() for top, bottom in rows]
    if any(box is None for box in bounds):
        return None
    first_right = bounds[0][2]
    short_rights = [box[2] for box in bounds[1:]]
    ending = max(short_rights)
    if not width * 0.12 <= ending <= width * 0.58 or first_right - ending < width * 0.25:
        return None
    if ending - min(short_rights) > lyric_height * 0.8:
        return None

    first_top, first_bottom = rows[0]
    lyric_columns, _ = ink.crop((0, first_top, width, first_bottom)).getprojection()
    # A shared system needs a clear cut through the notes and every verse.
    system_columns, _ = ink.crop((0, note_top, width, rows[-1][1])).getprojection()
    phrase_gaps = _find_runs(
        [not value for value in lyric_columns], min_ink=1, merge_gap=0,
    )
    for left, right in phrase_gaps:
        if left < ending or left - ending > lyric_height * 1.5:
            continue
        if right >= first_right or right - left + 1 < lyric_height * 0.42:
            continue
        clear = _find_runs(
            [not value for value in system_columns[left : right + 1]], min_ink=1, merge_gap=0,
        )
        if clear:
            start, end = max(clear, key=lambda run: run[1] - run[0])
            if end - start >= max(2, round(lyric_height * 0.12)):
                return left + (start + end) // 2
    return None


def _build_barlined_shared_layout(
    gray: Image.Image,
    counts: list[int],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    width, height = gray.size
    boxes = _components(_binary(gray, 185), width, height)
    bars = _aligned_barlines(boxes, width)
    if len(bars) < 4:
        return None
    bar_height = median(bottom - top + 1 for top, bottom in bars)
    if any(not 0.75 <= (bottom - top + 1) / bar_height <= 1.25 for top, bottom in bars):
        return None

    projection = _find_runs(counts, min_ink=max(3, round(width * 0.004)))
    note_tops = []
    for top, _ in bars:
        run_top = next((start for start, end in projection if start <= top <= end), top)
        note_tops.append(max(top - round(bar_height * 0.42), run_top))
    blocks: list[dict[str, Any]] = []
    for index, (_, bottom) in enumerate(bars):
        next_top = note_tops[index + 1] if index + 1 < len(bars) else height
        lyrics = _find_runs(
            counts[bottom + 1 : next_top],
            min_ink=max(5, round(width * 0.006)),
            merge_gap=max(4, round(bar_height * 0.08)),
        )
        rows = [
            [bottom + start - 2, bottom + end + 5]
            for start, end in lyrics
            if bar_height * 0.30 <= end - start + 1 <= bar_height * 0.85
        ]
        if not rows or rows[0][0] - bottom > bar_height * 0.65:
            return None
        rows = [[max(bottom + 1, start), min(next_top, end)] for start, end in rows]
        blocks.append(
            {
                "note_crop": [0, note_tops[index], width, rows[0][0]],
                "lyric_rows": rows,
            }
        )

    verse_count = len(blocks[0]["lyric_rows"])
    if verse_count < 2:
        return None
    repeat_count = 0
    for block in blocks:
        if len(block["lyric_rows"]) != verse_count:
            break
        repeat_count += 1
    if repeat_count < 3 or repeat_count == len(blocks):
        return None
    if any(len(block["lyric_rows"]) != 1 for block in blocks[repeat_count:]):
        return None

    shared = blocks[repeat_count - 1]
    note = shared["note_crop"]
    rows = shared["lyric_rows"]
    split_x = _split_short_verse_ending(gray, note, rows)
    if split_x is None:
        return None
    _, note_top, _, note_bottom = note
    shared["note_crop"] = [0, note_top, split_x, note_bottom]
    shared["lyric_rows"] = [[0, top, split_x, bottom] for top, bottom in rows]
    chorus_start = {
        "note_crop": [split_x, note_top, width, note_bottom],
        "lyric_rows": [[split_x, rows[0][0], width, rows[0][1]]],
    }
    # The full header joins the original first system. On compact pages, hide
    # any metadata glyphs that straddle that join above the first barlines.
    first_note_top = note_tops[0]
    compact_mask = [
        [max(0, left - 1), first_note_top, min(width, right + 2), bottom + 2]
        for left, top, right, bottom, _ in boxes
        if top <= first_note_top - bar_height * 0.10
        and first_note_top <= bottom < bars[0][0]
    ]
    if compact_mask:
        blocks[0]["compact_note_mask"] = compact_mask
    return blocks[:repeat_count], [chorus_start, *blocks[repeat_count:]]


def _build_auto_config(
    source_path: Path,
    image: Image.Image,
    lyric_runs: list[dict[str, Any]],
    note_runs: list[dict[str, Any]],
    *,
    separate_note_layer: bool = False,
    song_number: str = "",
    song_title: str = "",
) -> dict[str, Any]:
    width = image.width
    groups = _group_lyric_runs(
        lyric_runs,
        image_width=width,
        note_runs=note_runs if separate_note_layer else None,
    )
    if not groups:
        raise AutoLayoutError(
            "这张歌谱看起来不是多段诗歌，可能只有一段歌词。"
            "自动分段主要面向多段简谱，请确认图片是否选对。"
        )

    counts = Counter(len(group) for group in groups)
    viable_counts = {count: frequency for count, frequency in counts.items() if count >= 2}
    if not viable_counts:
        raise AutoLayoutError(
            "这张歌谱看起来不是多段诗歌，可能只有一段歌词。"
            "自动分段主要面向多段简谱，请确认图片是否选对。"
        )
    first_count = max(
        viable_counts,
        key=lambda count: (viable_counts[count], count),
    )

    main_groups, remaining = _partition_verse_groups(
        groups,
        first_count=first_count,
    )

    gray = image.convert("L")
    systems: list[dict[str, Any]] = []
    main_shared_prefix: dict[str, Any] | None = None
    previous_bottom = 0
    for group_index, group in enumerate(main_groups):
        lyric_top = int(group[0]["top"])
        if group_index == 0:
            lower_bound = max(0, lyric_top - 270)
        else:
            lower_bound = previous_bottom + 8
        note_range = _merge_note_runs(
            note_runs,
            lyric_top=lyric_top,
            lower_bound=lower_bound,
            image_width=width,
        )
        if note_range is None:
            raise AutoLayoutError(
                f"第 {group_index + 1} 组乐谱没有识别到简谱行。"
            )
        raw_note_top, raw_note_bottom = note_range
        note_top, note_bottom = note_range
        note_top = max(0, note_top - 8)
        note_bottom = min(lyric_top - 2, note_bottom + 8)
        lyric_rows = [
            [max(0, int(item["top"]) - 3), min(image.height, int(item["bottom"]) + 4)]
            for item in group
        ]
        system_right = width
        if group_index == len(main_groups) - 1:
            note_candidate = min(
                note_runs,
                key=lambda item: (
                    abs(int(item["top"]) - raw_note_top)
                    + abs(int(item["bottom"]) - raw_note_bottom)
                ),
                default=None,
            )
            if (
                note_candidate is not None
                and abs(int(note_candidate["top"]) - raw_note_top) <= 16
                and abs(int(note_candidate["bottom"]) - raw_note_bottom) <= 16
            ):
                split_x = _find_double_bar_split(
                    gray,
                    note_candidate,
                    image_width=width,
                )
                if split_x is not None and width * 0.12 <= split_x <= width * 0.84:
                    first_row = group[0]
                    row_top = max(0, int(first_row["top"]) - 3)
                    row_bottom = min(image.height, int(first_row["bottom"]) + 4)
                    left_ink = _ink_ratio(
                        gray,
                        (0, row_top, split_x, row_bottom),
                    )
                    right_ink = _ink_ratio(
                        gray,
                        (split_x, row_top, width, row_bottom),
                    )
                    later_lyrics = [
                        item
                        for item in lyric_runs
                        if int(item["top"]) > max(
                            int(row["bottom"]) for row in group
                        )
                        + 20
                        and _looks_like_lyric_run(item)
                        and 45 <= int(item["height"]) <= 90
                        and float(item["coverage"]) >= 0.30
                    ]
                    if left_ink >= 0.025 and right_ink >= 0.025 and later_lyrics:
                        system_right = split_x
                        lyric_rows = [
                            [
                                0,
                                max(0, int(item["top"]) - 3),
                                split_x,
                                min(image.height, int(item["bottom"]) + 4),
                            ]
                            for item in group
                        ]
                        main_shared_prefix = {
                            "note_crop": [split_x, note_top, width, note_bottom],
                            "lyric_rows": [
                                [
                                    split_x,
                                    row_top,
                                    width,
                                    row_bottom,
                                ]
                            ],
                        }
        systems.append(
            {
                "note_crop": [0, note_top, system_right, note_bottom],
                "lyric_rows": lyric_rows,
            }
        )
        previous_bottom = max(int(item["bottom"]) for item in group)

    first_note_top = int(systems[0]["note_crop"][1])
    header_bottom = max(40, first_note_top - 10)
    verse_labels = [f"第{index + 1}段" for index in range(first_count)]

    chorus: dict[str, Any] | None = None
    chorus_blocks: list[dict[str, Any]] = (
        [main_shared_prefix] if main_shared_prefix is not None else []
    )
    last_main_bottom = max(
        (int(item["bottom"]) for group in main_groups for item in group),
        default=0,
    )
    shared_split = _find_shared_verse_chorus_split(
        gray,
        gray,
        note_runs,
        lyric_runs,
        min_rows=first_count,
        last_main_bottom=last_main_bottom,
        image_height=image.height,
        image_width=width,
    )
    shared_lyric_ids: set[int] = set()
    if shared_split is not None:
        shared_note, split_x, shared_rows = shared_split
        shared_rows = shared_rows[:first_count]
        shared_note_top = max(0, int(shared_note["top"]) - 8)
        shared_note_bottom = min(
            int(shared_rows[0]["top"]) - 2,
            int(shared_note["bottom"]) + 8,
        )
        systems.append(
            {
                "note_crop": [0, shared_note_top, split_x, shared_note_bottom],
                "lyric_rows": [
                    [
                        0,
                        max(0, int(item["top"]) - 3),
                        split_x,
                        min(image.height, int(item["bottom"]) + 4),
                    ]
                    for item in shared_rows
                ],
            }
        )
        chorus_blocks.append(
            {
                "note_crop": [split_x, shared_note_top, width, shared_note_bottom],
                "lyric_rows": [
                    [
                        split_x,
                        max(0, int(shared_rows[0]["top"]) - 3),
                        width,
                        min(image.height, int(shared_rows[0]["bottom"]) + 4),
                    ]
                ],
            }
        )
        shared_lyric_ids = {id(item) for item in shared_rows}
        last_main_bottom = max(
            last_main_bottom,
            max(int(item["bottom"]) for item in shared_rows),
        )
        remaining = [
            group
            for group in remaining
            if not any(id(item) in shared_lyric_ids for item in group)
        ]

    content_cutoff = _find_content_cutoff(
        lyric_runs,
        start_y=last_main_bottom,
        image_width=width,
    )
    if content_cutoff is not None:
        remaining = [
            group
            for group in remaining
            if int(group[0]["top"]) < content_cutoff
        ]
    grouped_runs = {
        id(item)
        for group in [*main_groups, *remaining]
        for item in group
    }
    grouped_runs.update(shared_lyric_ids)
    unassigned_runs = [
        item
        for item in lyric_runs
        if id(item) not in grouped_runs
        and int(item["top"]) > last_main_bottom + 20
        and (content_cutoff is None or int(item["top"]) < content_cutoff)
    ]
    chorus_groups = list(remaining)
    for group in chorus_groups:
        lyric_top = int(group[0]["top"])
        note_range = _merge_note_runs(
            note_runs,
            lyric_top=lyric_top,
            lower_bound=max(0, lyric_top - 300),
            image_width=width,
        )
        if note_range is None:
            continue
        if _range_matches_stronger_lyric_band(note_range, group[0], lyric_runs):
            continue
        note_top, note_bottom = note_range
        block_top = max(0, note_top - 8)
        block_bottom = min(lyric_top - 2, note_bottom + 8)
        if block_bottom - block_top < 35:
            continue
        lyric_rows = [
            [
                max(0, int(item["top"]) - 3),
                min(image.height, int(item["bottom"]) + 4),
            ]
            for item in group
        ]
        chorus_blocks.append(
            {
                "note_crop": [0, block_top, width, block_bottom],
                "lyric_rows": lyric_rows,
            }
        )
    chorus_blocks.extend(
        _build_tail_chorus_blocks(
            unassigned_runs,
            start_y=last_main_bottom,
            image_width=width,
            image_height=image.height,
        )
    )
    if chorus_blocks:
        chorus = {"label": "副歌", "blocks": chorus_blocks}

    return _make_auto_config(
        source_path, image, systems, verse_labels, chorus, header_bottom,
        song_number=song_number, song_title=song_title,
    )


def _make_auto_config(
    source_path: Path,
    image: Image.Image,
    systems: list[dict[str, Any]],
    verse_labels: list[str],
    chorus: dict[str, Any] | None,
    header_bottom: int,
    *,
    song_number: str,
    song_title: str,
) -> dict[str, Any]:
    width = image.width
    stem = _safe_stem(source_path)
    detected_number, detected_title = _split_title(stem)
    number = (song_number or detected_number).strip()
    title = (song_title or detected_title or stem).strip()
    prefix = f"{number}-{title}" if number else title

    return {
        "base_dir": str(source_path.parent),
        "source": str(source_path),
        "output_dir": str(source_path.parent / "outputs" / prefix),
        "song": {
            "number": number,
            "title": title,
            "file_prefix": prefix,
        },
        "header_crop": [0, 0, width, header_bottom],
        "page": {
            "width": width,
            "background": [255, 255, 255],
            "bottom_margin": 50,
        },
        "page_label": _positioned_page_label(image, width, header_bottom),
        "verse_labels": verse_labels,
        "bold_mode": "none",
        "bold_strength": 0,
        "systems": systems,
        "options": {
            "include_chorus_on_verse_pages": False,
            "make_chorus_page": bool(chorus),
        },
        **({"chorus": chorus} if chorus else {}),
        "_auto_layout": True,
    }


def _scale_layout(
    config: dict[str, Any],
    *,
    image: Image.Image,
    source_path: Path,
) -> dict[str, Any]:
    """Map a layout measured on a resized copy back onto the original image."""
    width_scale = image.width / config["page"]["width"]
    height_scale = image.height / int(config["_analysis_height"])

    def scale_box(box: list[int]) -> list[int]:
        if len(box) == 2:
            return [
                int(round(box[0] * height_scale)),
                int(round(box[1] * height_scale)),
            ]
        return [
            int(round(box[0] * width_scale)),
            int(round(box[1] * height_scale)),
            int(round(box[2] * width_scale)),
            int(round(box[3] * height_scale)),
        ]

    config["header_crop"] = scale_box(config["header_crop"])
    config["page"]["width"] = image.width
    for system in config["systems"]:
        system["note_crop"] = scale_box(system["note_crop"])
        system["lyric_rows"] = [scale_box(row) for row in system["lyric_rows"]]
        if "compact_note_mask" in system:
            system["compact_note_mask"] = [scale_box(box) for box in system["compact_note_mask"]]
    chorus = config.get("chorus")
    if chorus:
        for block in chorus["blocks"]:
            block["note_crop"] = scale_box(block["note_crop"])
            block["lyric_rows"] = [scale_box(row) for row in block["lyric_rows"]]
    config["page_label"] = _positioned_page_label(
        image,
        image.width,
        config["header_crop"][3],
    )
    config["base_dir"] = str(source_path.parent)
    config["source"] = str(source_path)
    config.pop("_analysis_height", None)
    return config


def _run_jianpu_detector(
    image: Image.Image,
    source_path: Path,
    analysis: Image.Image,
    *,
    song_number: str,
    song_title: str,
) -> dict[str, Any]:
    lyric_gray, note_gray, has_separate_note_layer = _separate_color_layers(analysis)
    lyric_counts = _row_counts(lyric_gray)
    shared = None
    if not has_separate_note_layer:
        shared = _build_barlined_shared_layout(lyric_gray, lyric_counts)
    if shared is not None:
        systems, chorus_blocks = shared
        verse_count = len(systems[0]["lyric_rows"])
        config = _make_auto_config(
            source_path,
            analysis,
            systems,
            [f"第{index + 1}段" for index in range(verse_count)],
            {"label": "副歌", "blocks": chorus_blocks},
            systems[0]["note_crop"][1],
            song_number=song_number,
            song_title=song_title,
        )
    else:
        min_ink = max(12, int(analysis.width * 0.012))
        note_counts = _row_counts(note_gray) if has_separate_note_layer else lyric_counts
        lyric_raw_runs = _split_tall_lyric_runs(
            lyric_gray,
            _find_runs(lyric_counts, min_ink=min_ink),
            image_width=analysis.width,
        )
        note_raw_runs = _find_runs(note_counts, min_ink=min_ink)
        lyric_runs = [
            _measure_run(lyric_gray, run)
            for run in lyric_raw_runs
            if run[1] - run[0] + 1 >= 4
        ]
        note_runs = [
            _measure_run(note_gray, run)
            for run in note_raw_runs
            if run[1] - run[0] + 1 >= 4
        ]
        config = _build_auto_config(
            source_path,
            analysis,
            lyric_runs,
            note_runs,
            separate_note_layer=has_separate_note_layer,
            song_number=song_number,
            song_title=song_title,
        )
    if analysis is image:
        return config
    config["_analysis_height"] = analysis.height
    return _scale_layout(config, image=image, source_path=source_path)


def _detect_jianpu_layout(
    image: Image.Image,
    source_path: Path,
    *,
    song_number: str = "",
    song_title: str = "",
) -> dict[str, Any]:
    """Run the numbered-score detector, retrying at normalised widths.

    The original detector was tuned for a particular scan size, so a page that
    fails at its native resolution often succeeds once the width is normalised.
    Every attempt is scored by how much of the score it explains, and the most
    complete layout wins; native resolution breaks ties so established layouts
    keep their current output.
    """
    candidates: list[int] = []
    if image.width >= 1200:
        candidates.append(image.width)
    for width in (1600, 2000, 2400):
        if width not in candidates and 1600 <= width <= 3400:
            candidates.append(width)

    best_config: dict[str, Any] | None = None
    best_score: tuple[int, int, int] | None = None
    errors: list[str] = []
    for width in candidates:
        analysis = image
        if width != image.width:
            analysis = image.resize(
                (width, max(1, round(image.height * width / image.width))),
                Image.LANCZOS,
            )
        try:
            config = _run_jianpu_detector(
                image,
                source_path,
                analysis,
                song_number=song_number,
                song_title=song_title,
            )
        except AutoLayoutError as error:
            errors.append(str(error))
            continue
        verse_count = len(config.get("verse_labels", []))
        counts = [len(system["lyric_rows"]) for system in config["systems"]]
        if not counts or verse_count < 1:
            errors.append(f"{width}px 下没有识别到歌词行。")
            continue
        exact = sum(1 for count in counts if count == verse_count)
        clean = 1 if len(counts) >= 2 and exact == len(counts) else 0
        chorus_rows = sum(
            len(block.get("lyric_rows", []))
            for block in (config.get("chorus") or {}).get("blocks", [])
        )
        score = (
            clean,
            exact * verse_count,
            sum(counts) + chorus_rows,
        )
        if best_score is None or score > best_score:
            best_score = score
            best_config = config
        if clean:
            break
    if best_config is not None:
        return best_config
    raise AutoLayoutError(
        errors[-1] if errors else "没有识别到多段歌词。"
    )


def detect_layout(
    source_path: str | Path,
    *,
    song_number: str = "",
    song_title: str = "",
) -> dict[str, Any]:
    """Detect the score layout of one hymn page.

    Pages with five-line staves (optionally combined with jianpu) are parsed
    by the staff-aware detector.  Plain numbered scores go through the lyric
    group detector, which now runs on a width-normalised copy so the same
    thresholds work for phone screenshots and high-resolution scans alike.
    """
    source_path = Path(source_path).resolve()
    if not source_path.is_file():
        raise AutoLayoutError(f"歌谱图片不存在：{source_path}")
    try:
        image = ImageOps.exif_transpose(Image.open(source_path)).convert("RGB")
    except Exception as error:
        raise AutoLayoutError(f"无法读取歌谱图片：{error}") from error

    from .staff_layout import detect_staff_layout

    staff_config = detect_staff_layout(
        image,
        source_path,
        song_number=song_number,
        song_title=song_title,
    )
    if staff_config is not None:
        return staff_config
    return _detect_jianpu_layout(
        image,
        source_path,
        song_number=song_number,
        song_title=song_title,
    )
