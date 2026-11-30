"""Render the LongMemEval-S reader comparison chart used in the README.

Usage (from the repository root):

    python3 tools/benchmarks/render_longmemeval_chart.py

Reads docs/benchmarks/longmemeval-s-results.json and writes
assets/benchmarks/longmemeval-s-readers.svg.
"""

from __future__ import annotations

import json
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "docs/benchmarks/longmemeval-s-results.json"
TARGET = ROOT / "assets/benchmarks/longmemeval-s-readers.svg"

# Palette from the Titan system card (validated for CVD separation on SURFACE).
SURFACE = "#111118"
LINE = "#26262F"
GRID = "#1E1E27"
INK = "#F5F1F0"
MUTED = "#B8B0B2"
DIM = "#7E7578"
RUBRIC = "#E02B58"
STRICT = "#3FA894"
FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"

WIDTH = 960
PAD = 40
LABEL_W = 170
VALUE_W = 64
TOP = 132
ROW_H = 50
BAR_H = 14
STRICT_H = 8
GAP = 2
RADIUS = 4


def bar(x: float, y: float, w: float, h: float, color: str) -> str:
    """Bar anchored square at the baseline with rounded data end."""
    r = min(RADIUS, w, h / 2)
    return (
        f'<path d="M{x:.1f},{y:.1f} h{w - r:.1f} a{r},{r} 0 0 1 {r},{r} '
        f'v{h - 2 * r:.1f} a{r},{r} 0 0 1 -{r},{r} h-{w - r:.1f} z" fill="{color}"/>'
    )


def text(x: float, y: float, body: str, *, size: int, color: str,
         weight: int = 400, anchor: str = "start") -> str:
    return (
        f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" font-weight="{weight}" '
        f'fill="{color}" text-anchor="{anchor}">{escape(body)}</text>'
    )


def render(data: dict) -> str:
    readers = sorted(data["readers"], key=lambda r: (-r["rubric_pct"], -r["strict_pct"]))
    plot_x = PAD + LABEL_W
    plot_w = WIDTH - plot_x - PAD - VALUE_W
    plot_bottom = TOP + ROW_H * len(readers)
    height = plot_bottom + 92

    def sx(pct: float) -> float:
        return plot_x + plot_w * pct / 100

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{height}" '
        f'viewBox="0 0 {WIDTH} {height}" font-family="{FONT}" role="img" '
        f'aria-labelledby="title desc">',
        "<title id=\"title\">LongMemEval-S accuracy by reader model with Titan R5 memory</title>",
        "<desc id=\"desc\">"
        + escape("; ".join(
            f"{r['reader']}: rubric {r['rubric_pct']:.1f}%, strict {r['strict_pct']:.1f}%"
            for r in readers))
        + "</desc>",
        f'<rect x="0.5" y="0.5" width="{WIDTH - 1}" height="{height - 1}" rx="16" '
        f'fill="{SURFACE}" stroke="{LINE}"/>',
        text(PAD, 50, "LongMemEval-S: Titan R5 memory with eight reader models",
             size=20, color=INK, weight=600),
        text(PAD, 76, f"{data['cases']} questions · official rubric · one judge (GPT-6.2 Sol) "
             "· development set", size=13, color=MUTED),
    ]

    # Legend
    lx = PAD
    for label, color in (("Rubric accuracy", RUBRIC), ("Strict delivery", STRICT)):
        out.append(f'<rect x="{lx}" y="96" width="12" height="12" rx="3" fill="{color}"/>')
        out.append(text(lx + 18, 106.5, label, size=13, color=MUTED))
        lx += 150

    # Grid and axis
    for tick in (0, 25, 50, 75, 100):
        x = sx(tick)
        out.append(f'<line x1="{x:.1f}" y1="{TOP - 8}" x2="{x:.1f}" y2="{plot_bottom}" '
                   f'stroke="{GRID if tick else LINE}" stroke-width="1"/>')
        out.append(text(x, plot_bottom + 20, f"{tick}%", size=11, color=DIM, anchor="middle"))

    # Rows
    for i, r in enumerate(readers):
        y = TOP + i * ROW_H + (ROW_H - BAR_H - GAP - STRICT_H) / 2 - 4
        out.append(text(plot_x - 16, y + BAR_H - 1, r["reader"], size=14, color=INK,
                        anchor="end"))
        out.append(bar(plot_x, y, sx(r["rubric_pct"]) - plot_x, BAR_H, RUBRIC))
        out.append(text(sx(r["rubric_pct"]) + 8, y + BAR_H - 2, f"{r['rubric_pct']:.1f}%",
                        size=13, color=INK, weight=600))
        sy = y + BAR_H + GAP
        out.append(bar(plot_x, sy, sx(r["strict_pct"]) - plot_x, STRICT_H, STRICT))
        out.append(text(sx(r["strict_pct"]) + 8, sy + STRICT_H, f"{r['strict_pct']:.1f}%",
                        size=11, color=MUTED))

    out.append(text(PAD, height - 36,
                    "R5 was tuned on these same 500 cases, so these are development-set results, "
                    "not a held-out score.", size=12, color=DIM))
    out.append(text(PAD, height - 18,
                    "Strict delivery scores answers that needed JSON format recovery as zero.",
                    size=12, color=DIM))
    out.append("</svg>")
    return "\n".join(out) + "\n"


def main() -> None:
    data = json.loads(SOURCE.read_text())
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(render(data))
    print(f"wrote {TARGET.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
