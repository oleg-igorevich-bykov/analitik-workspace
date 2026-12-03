from collections import defaultdict, deque
from io import BytesIO
import math
import os
from pathlib import Path
import textwrap

from PIL import Image, ImageDraw, ImageFont

INK = "#213740"
TEAL = "#17695e"
COLORS = (TEAL, "#4976a5", "#b56536", "#75558d", "#8a7729", "#407d82")


def font(size, bold=False):
    fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    candidates = (fonts / ("arialbd.ttf" if bold else "arial.ttf"),
                  Path("/usr/share/fonts/truetype/dejavu") / ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"))
    for path in candidates:
        if path.is_file():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size=size)


def png(image):
    stream = BytesIO()
    image.save(stream, format="PNG", optimize=True)
    return stream.getvalue()


def shorten(text, size):
    text = str(text)
    return text if len(text) <= size else text[:size - 1] + "…"


def chart_image(title, kind, headers, rows):
    """Draw a standalone chart with a numeric scale or labeled shares."""
    heading, normal, small = font(29, True), font(20), font(17)
    image = Image.new("RGB", (1160, 695), "white")
    draw = ImageDraw.Draw(image)
    draw.text((56, 35), shorten(title, 74), fill=INK, font=heading)
    if kind == "pie":
        total = sum(row[1] for row in rows)
        angle = -90
        for i, (label, value) in enumerate(rows):
            color = COLORS[i % len(COLORS)]
            end = angle + 360 * (value / total)
            if value:
                draw.pieslice((80, 124, 550, 594), angle, end, fill=color, outline="white", width=2)
            y = 119 + i * 48
            draw.rounded_rectangle((635, y + 4, 652, y + 21), radius=3, fill=color)
            draw.text((668, y), shorten(label, 27), fill=INK, font=normal)
            share = ("{:.1f}%".format(100 * value / total)).replace(".", ",")
            draw.text((1100, y), share, fill=INK, font=normal, anchor="ra")
            angle = end
        return png(image)
    values = [value for row in rows for value in row[1:] if value is not None]
    low, high = min(0, *values), max(0, *values)
    if high == low:
        high = low + 1
    left, right, top, bottom = 123, 1100, 145, 550
    step = (right - left) / len(rows)
    def yy(value):
        return bottom - (bottom - top) * (value - low) / (high - low)
    for i in range(6):
        value = low + (high - low) * i / 5
        y = yy(value)
        draw.line((left, y, right, y), fill="#e0e8e9", width=1)
        draw.text((left - 12, y), format(value, ".4g").replace(".", ","), font=small, fill=INK, anchor="rm")
    draw.line((left, yy(0), right, yy(0)), fill="#869c9d", width=2)
    label_stride = max(1, math.ceil(len(rows) / 9))
    label_size = max(6, int(step * label_stride / 10))
    for i, row in enumerate(rows):
        x = left + step * (i + 0.5)
        if i % label_stride == 0:
            draw.text((x, bottom + 18), shorten(row[0], label_size), font=small, fill=INK, anchor="ma")
    count = len(headers) - 1
    for j, name in enumerate(headers[1:]):
        color = COLORS[j]
        legend_x = 70 + (j % 3) * 365
        legend_y = 86 + (j // 3) * 30
        draw.rounded_rectangle((legend_x, legend_y + 3, legend_x + 16, legend_y + 19), radius=3, fill=color)
        draw.text((legend_x + 26, legend_y), shorten(name, 29), font=small, fill=INK)
        previous = None
        for i, row in enumerate(rows):
            value = row[j + 1]
            if value is None:
                previous = None
                continue
            x, y = left + step * (i + 0.5), yy(value)
            if kind == "bar":
                width = step * 0.76 / count
                bx = x + (j - count / 2) * width
                draw.rectangle((bx, min(y, yy(0)), max(bx + 1, bx + width - 2), max(y, yy(0))), fill=color)
            else:
                if previous:
                    draw.line((*previous, x, y), fill=color, width=4)
                draw.ellipse((x - 5, y - 5, x + 5, y + 5), fill=color)
                previous = (x, y)
    return png(image)


def flowchart_image(title, nodes, edges):
    """Arrange process steps in levels and draw labeled directed connections."""
    outgoing, incoming = defaultdict(list), defaultdict(int)
    for start, end, _ in edges:
        outgoing[start].append(end)
        incoming[end] += 1
    roots = [key for key in nodes if not incoming[key]]
    levels = dict.fromkeys(roots, 0)
    queue = deque(roots)
    for root in [None, *nodes]:
        if root is not None and root in levels:
            continue
        if root is not None:
            levels[root] = max(levels.values(), default=-1) + 1
            queue.append(root)
        while queue:
            current = queue.popleft()
            for dest in outgoing[current]:
                if dest not in levels:
                    levels[dest] = levels[current] + 1
                    queue.append(dest)
    rows = defaultdict(list)
    for key, level in levels.items():
        rows[level].append(key)
    step_x, step_y, node_w, node_h, margin = 275, 155, 218, 86, 72
    columns = max(map(len, rows.values()))
    width = max(700, columns * step_x + margin * 2)
    height = max(levels.values()) * step_y + 263
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    draw.text((width / 2, 30), shorten(title, 81), fill=INK, font=font(25, True), anchor="ma")
    positions = {}
    for layer, keys in rows.items():
        for i, key in enumerate(keys):
            positions[key] = (width / 2 + (i - (len(keys) - 1) / 2) * step_x, 144 + layer * step_y)
    labels = []
    for index, (start, end, label) in enumerate(edges):
        x, y = positions[start]
        tx, ty = positions[end]
        if levels[end] == levels[start] + 1:
            mid = (y + ty) / 2 + (index % 3 - 1) * 8
            points = [(x, y + node_h / 2), (x, mid), (tx, mid), (tx, ty - node_h / 2)]
            label_position = ((x + tx) / 2, mid - 7, "ms") if abs(x - tx) > 65 else (x - 12, mid, "rs")
        elif start == end:
            lane = x + node_w / 2 + 27
            points = [(x + node_w / 2, y + 14), (lane, y + 14), (lane, y - 14), (x + node_w / 2, y - 14)]
            label_position = (lane, y - 23, "ms")
        else:
            rightward = index % 2 == 0
            sign = 1 if rightward else -1
            lane = (width - 19 - 10 * (index % 6) if rightward else 19 + 10 * (index % 6))
            depart = y + node_h / 2 + 14 + (index % 3) * 5
            arrive = ty - node_h / 2 - 15 - (index % 3) * 5
            points = [(x, y + node_h / 2), (x, depart), (lane, depart), (lane, arrive),
                      (tx + sign * 9, arrive), (tx + sign * 9, ty - node_h / 2)]
            label_position = ((x + lane) / 2, depart - 7, "ms")
        draw.line(points, fill="#587477", width=3, joint="curve")
        px, py = points[-2]
        ax, ay = points[-1]
        angle = math.atan2(ay - py, ax - px)
        tip = [(ax, ay)] + [(ax - 11 * math.cos(angle + off), ay - 11 * math.sin(angle + off)) for off in (-0.5, 0.5)]
        draw.polygon(tip, fill="#587477")
        if label:
            labels.append((label_position, shorten(label, 21)))
    weight = font(15, True)
    for (lx, ly, anchor), label in labels:
        box = draw.textbbox((lx, ly), label, font=weight, anchor=anchor)
        draw.rectangle((box[0] - 3, box[1] - 2, box[2] + 3, box[3] + 2), fill="white")
        draw.text((lx, ly), label, fill=TEAL, font=weight, anchor=anchor)
    for key, (x, y) in positions.items():
        label, kind = nodes[key]
        bounds = (x - node_w / 2, y - node_h / 2, x + node_w / 2, y + node_h / 2)
        if kind == "decision":
            draw.polygon([(x, bounds[1]), (bounds[2], y), (x, bounds[3]), (bounds[0], y)],
                         fill="#fff3d9", outline="#9e772c", width=2)
        else:
            draw.rounded_rectangle(bounds, radius=32 if kind in {"start", "end"} else 11,
                                   fill="#dceee8" if kind in {"start", "end"} else "#eef5f7",
                                   outline="#739d9a", width=2)
        lines = textwrap.wrap(label, width=16 if kind == "decision" else 23)
        if len(lines) > 3:
            lines = [*lines[:2], shorten(" ".join(lines[2:]), 16 if kind == "decision" else 23)]
        draw.multiline_text((x, y), "\n".join(lines), fill=INK, font=font(17, kind == "decision"),
                            spacing=2, align="center", anchor="mm")
    return png(image)
