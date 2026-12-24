#!/usr/bin/env python3
"""Render the PaperGuide palette gallery (assets/palette_gallery.png).

Each row is one paper-wide master system: rich-pastel architecture blocks,
a 3-series contrast bar chart, a same-hue progression bar chart and a
3-line chart that reuses the contrast colors. The text under each row
reports CIE L* of the three contrast colors (grayscale separation) and the
smallest pairwise CIELAB distance after deutan / protan simulation
(Machado et al. 2009, severity 1.0).

Usage (needs matplotlib + numpy):
    uv run --no-project --with matplotlib --with numpy \
        python scripts/render_palette_gallery.py [-o assets/palette_gallery.png]
"""
from __future__ import annotations

import argparse
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from matplotlib.patches import FancyBboxPatch  # noqa: E402

# name, use case, architecture blocks, contrast (baseline, key comparison, ours),
# same-hue progression (weakest baseline -> ... -> ours)
SYSTEMS = [
    {
        "name": "1. NeuRex Original: Green × Bright Yellow × Business Blue",
        "use": "Architecture / Hardware",
        "arch": [("Non-core", "#E8E6E5"), ("Blue", "#BDD7EE"), ("Green", "#C6E0B4"),
                 ("Peach", "#F8CBAD"), ("Yellow", "#FFE699")],
        "contrast": ["#70AD45", "#FDC010", "#4971B7"],
        "prog": ["#D0CECE", "#B4C7E7", "#8FAADC", "#4971B7"],
    },
    {
        "name": "2. Indigo Violet: Sea Green × Sun Gold × Indigo Violet",
        "use": "ML / Vision / NeurIPS-ICLR",
        "arch": [("Non-core", "#E9E8EE"), ("Violet", "#D3CCEC"), ("Mint", "#C2E6DC"),
                 ("Gold", "#FCE3A4"), ("Peach", "#F7D3C5")],
        "contrast": ["#4FB59E", "#F6C34A", "#6454A9"],
        "prog": ["#D5D3DC", "#C6BEE6", "#9A8DD0", "#6454A9"],
    },
    {
        "name": "3. Crimson Bauhaus: Steel Blue × Warm Gold × Crimson",
        "use": "Graphics / 3DGS / Compression",
        "arch": [("Non-core", "#E8E6E6"), ("Rose", "#F3C9C6"), ("Steel", "#C6D8EF"),
                 ("Gold", "#FBE2A2"), ("Sage", "#D2E5C6")],
        "contrast": ["#5D8FCB", "#F5C24C", "#C0464A"],
        "prog": ["#D5D1D1", "#F2BEB9", "#DE8580", "#C0464A"],
    },
    {
        "name": "4. Forest Apricot: Sky Blue × Apricot × Forest Green",
        "use": "Systems / Journals / Efficiency",
        "arch": [("Non-core", "#E6E8E6"), ("Green", "#C4E3CD"), ("Sky", "#C8DDF2"),
                 ("Apricot", "#FBD6B1"), ("Lilac", "#DDD5EE")],
        "contrast": ["#5C9BD6", "#F6A94F", "#2D7A50"],
        "prog": ["#D2D7D3", "#B7DCC3", "#72B48E", "#2D7A50"],
    },
]

EDGE = "#1A1A1A"
GRID = "#C8C8C8"
TEXT = "#222222"
SUB = "#555555"


# ---------- color science helpers ----------
def _rgb(h: str) -> np.ndarray:
    h = h.lstrip("#")
    return np.array([int(h[i:i + 2], 16) for i in (0, 2, 4)]) / 255


def _lin(c):
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)


def _delin(c):
    c = np.clip(c, 0, 1)
    return np.where(c <= 0.0031308, c * 12.92, 1.055 * c ** (1 / 2.4) - 0.055)


def _lab(rgb):
    m = np.array([[0.4124, 0.3576, 0.1805], [0.2126, 0.7152, 0.0722], [0.0193, 0.1192, 0.9505]])
    xyz = m @ _lin(rgb) / np.array([0.95047, 1.0, 1.08883])
    f = np.where(xyz > 0.008856, np.cbrt(xyz), 7.787 * xyz + 16 / 116)
    return np.array([116 * f[1] - 16, 500 * (f[0] - f[1]), 200 * (f[1] - f[2])])


_DEUTAN = np.array([[0.367322, 0.860646, -0.227968], [0.280085, 0.672501, 0.047413],
                    [-0.011820, 0.042940, 0.968881]])
_PROTAN = np.array([[0.152286, 1.052583, -0.204868], [0.114503, 0.786281, 0.099216],
                    [-0.003882, -0.048116, 1.051998]])


def contrast_metrics(hexes):
    rgbs = [_rgb(h) for h in hexes]
    lstar = [_lab(c)[0] for c in rgbs]

    def min_de(mat):
        sims = [_delin(mat @ _lin(c)) for c in rgbs]
        return min(np.linalg.norm(_lab(sims[i]) - _lab(sims[j]))
                   for i in range(len(sims)) for j in range(i + 1, len(sims)))

    return lstar, min_de(_DEUTAN), min_de(_PROTAN)


# ---------- panels ----------
def style_axes(ax):
    ax.spines[["top", "right"]].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_linewidth(0.8)
    ax.yaxis.grid(True, ls=(0, (4, 3)), lw=0.5, color=GRID)
    ax.set_axisbelow(True)
    ax.tick_params(labelsize=9, width=0.8, length=3)


def draw_arch(ax, blocks):
    ax.set_xlim(0, 5)
    ax.set_ylim(0, 1)
    ax.axis("off")
    for i, (label, color) in enumerate(blocks):
        x = i + 0.06
        ax.add_patch(FancyBboxPatch((x, 0.30), 0.88, 0.58, boxstyle="round,pad=0,rounding_size=0.06",
                                    fc=color, ec=EDGE, lw=1.0, mutation_aspect=0.5))
        ax.text(x + 0.44, 0.59, label, ha="center", va="center", fontsize=10.5,
                fontweight="bold", color=TEXT)
        ax.text(x + 0.44, 0.17, color.upper(), ha="center", va="center", fontsize=9, color=SUB)


SCENES = ["Scene A", "Scene B", "Scene C"]


def draw_contrast(ax, colors):
    vals = np.array([[2.4, 3.1, 1.0], [1.9, 4.2, 0.95], [2.8, 3.6, 0.9]])
    labels = ["Baseline", "Key comp.", "Ours"]
    w = 0.26
    x = np.arange(3)
    for k in range(3):
        ax.bar(x + (k - 1) * w, vals[:, k], w, color=colors[k], ec=EDGE, lw=0.5,
               label=f"{labels[k]} {colors[k].upper()}")
    ax.set_xticks(x, SCENES)
    ax.set_ylim(0, 5.6)
    ax.set_yticks([0, 2, 4])
    style_axes(ax)
    ax.legend(loc="upper center", ncol=3, fontsize=9, frameon=True, edgecolor=EDGE,
              fancybox=False, handlelength=1.0, handletextpad=0.4, columnspacing=0.9,
              borderpad=0.35).get_frame().set_linewidth(0.8)


def draw_progression(ax, colors):
    vals = np.array([[1.5, 2.2, 3.0, 3.8], [1.2, 2.0, 2.8, 3.5], [1.8, 2.6, 3.3, 4.3]])
    labels = ["B1", "B2", "B3", "Ours"]
    w = 0.2
    x = np.arange(3)
    for k in range(4):
        ax.bar(x + (k - 1.5) * w, vals[:, k], w, color=colors[k], ec=EDGE, lw=0.5,
               label=f"{labels[k]} {colors[k].upper()}")
    ax.set_xticks(x, SCENES)
    ax.set_ylim(0, 5.6)
    ax.set_yticks([0, 2, 4])
    style_axes(ax)
    ax.legend(loc="upper center", ncol=4, fontsize=8.6, frameon=True, edgecolor=EDGE,
              fancybox=False, handlelength=0.9, handletextpad=0.3, columnspacing=0.6,
              borderpad=0.35).get_frame().set_linewidth(0.8)


def draw_lines(ax, colors):
    x = np.array([1, 2, 4, 8, 16])
    ys = [np.array([28.1, 29.4, 30.3, 30.9, 31.2]),
          np.array([26.0, 27.9, 29.5, 30.6, 31.5]),
          np.array([29.6, 30.8, 31.7, 32.3, 32.6])]
    markers = ["s", "^", "o"]
    labels = ["Baseline", "Key comp.", "Ours"]
    for c, y, m, lab in zip(colors, ys, markers, labels):
        ax.plot(x, y, color=c, lw=1.8, marker=m, ms=6.2, mec=EDGE, mew=0.6, label=lab, zorder=3)
    ax.set_xscale("log", base=2)
    ax.set_xticks(x, [str(v) for v in x])
    ax.set_ylim(25.2, 34.4)
    ax.set_yticks([26, 28, 30, 32, 34])
    ax.set_xlabel("Bit budget (Mb)", fontsize=9, labelpad=1)
    style_axes(ax)
    ax.legend(loc="upper center", ncol=3, fontsize=9, frameon=True, edgecolor=EDGE,
              fancybox=False, handlelength=1.8, handletextpad=0.4, columnspacing=0.9,
              borderpad=0.35).get_frame().set_linewidth(0.8)


def render(out: Path) -> None:
    plt.rcParams.update({
        "font.family": "serif",
        "font.serif": ["Liberation Serif", "Times New Roman", "DejaVu Serif"],
        "mathtext.fontset": "stix",
        "pdf.fonttype": 42,
        "ps.fonttype": 42,
        "axes.edgecolor": TEXT,
        "xtick.color": TEXT,
        "ytick.color": TEXT,
    })
    n = len(SYSTEMS)
    fig = plt.figure(figsize=(20, 3.1 * n + 1.5))
    top = 1 - 1.75 / fig.get_figheight()
    gs = fig.add_gridspec(n, 4, width_ratios=[1.35, 1, 1, 1], left=0.025, right=0.99,
                          top=top, bottom=0.04, hspace=0.62, wspace=0.16)
    fig.suptitle("PaperGuide Palette Systems: one master system per paper "
                 "(pastel architecture + high-clarity contrast + same-hue progression)",
                 fontsize=17, fontweight="bold", y=1 - 0.25 / fig.get_figheight())
    headers = ["Architecture rich pastel (S≈25–45%)", "Data: 3-series contrast bars",
               "Data: same-hue progression (Ours)", "Data: the same 3 colors as lines"]

    for r, sysd in enumerate(SYSTEMS):
        axes = [fig.add_subplot(gs[r, c]) for c in range(4)]
        draw_arch(axes[0], sysd["arch"])
        draw_contrast(axes[1], sysd["contrast"])
        draw_progression(axes[2], sysd["prog"])
        draw_lines(axes[3], sysd["contrast"])
        if r == 0:
            for ax, h in zip(axes, headers):
                bb = ax.get_position()
                fig.text((bb.x0 + bb.x1) / 2, 1 - 0.85 / fig.get_figheight(), h, ha="center",
                         fontsize=13, color=SUB, fontweight="bold")
        lstar, dd, dp = contrast_metrics(sysd["contrast"])
        bb0 = axes[0].get_position()
        bb1 = axes[1].get_position()
        y = bb1.y1 + 0.022
        fig.text(bb0.x0 + 0.003, y, f"{sysd['name']}  —  {sysd['use']}", fontsize=13.5,
                 fontweight="bold", color=TEXT, va="bottom")
        fig.text(0.99, y, "contrast L* " + " / ".join(f"{v:.0f}" for v in lstar)
                 + f"   ·   min ΔE deutan {dd:.0f} / protan {dp:.0f}",
                 fontsize=10, color=SUB, ha="right", va="bottom")

    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=150, facecolor="white")
    plt.close(fig)


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-o", "--output", type=Path, default=root / "assets" / "palette_gallery.png")
    args = ap.parse_args()
    render(args.output)
    for s in SYSTEMS:
        lstar, dd, dp = contrast_metrics(s["contrast"])
        print(f"{s['name'][:2]} L*={[round(v) for v in lstar]} deutan={dd:.0f} protan={dp:.0f}")
    print(args.output)


if __name__ == "__main__":
    main()
