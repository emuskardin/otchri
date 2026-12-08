"""Render a recorded Otchri session (a project's event log) as an animated GIF.

    uv run python demo/replay.py --project demo/shop/project --out docs/demo.gif \
        --finding "session survives logout=login,logout,orders" \
        --finding "order confirmed without payment=login,add_item,checkout,pay,cancel,add_item,checkout,confirm"

Left: what the agent did, from the server's event log. Right: the hypothesis of each learning round, drawn on the
final model's layout so states appear in place. Counterexamples are highlighted; then each finding's input sequence
is traced on the final model. Nothing is scripted: every line and every graph comes from the recorded events.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import shlex
import subprocess
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from otchri.analysis.model import run as run_model
from otchri.core.store import TraceStore

W, H = 1440, 810
LEFT = 480  # width of the log panel
FONT_DIR = Path("/usr/share/fonts/truetype/dejavu")
BG, INK, MUTED, RULE = "#ffffff", "#16181d", "#6b7280", "#d5d9e0"
PANEL = "#f4f6f9"
BLUE, AMBER, RED, GREEN = "#1f5fd6", "#c26a00", "#cf222e", "#1a7f37"


def font(name: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT_DIR / name), size)


F_LOG = font("DejaVuSansMono.ttf", 16)
F_LOG_B = font("DejaVuSansMono-Bold.ttf", 16)
F_HEAD = font("DejaVuSans-Bold.ttf", 26)
F_SUB = font("DejaVuSans.ttf", 17)
F_INTRO = font("DejaVuSans.ttf", 21)
F_INTRO_B = font("DejaVuSans-Bold.ttf", 21)
F_NODE = font("DejaVuSans-Bold.ttf", 13)
F_EDGE = font("DejaVuSans.ttf", 12)


# -- layout of the final model (graphviz) ---------------------------------------------------------------------------
@dataclass
class Layout:
    nodes: dict[str, tuple[float, float, float, float]]  # centre x, y, half width, half height (px)
    edges: dict[tuple[str, str], dict]
    node_font: ImageFont.FreeTypeFont
    node_font_bold: ImageFont.FreeTypeFont
    edge_font: ImageFont.FreeTypeFont
    lines: dict[str, list[str]]  # per state: its id, then its label wrapped as the box was sized for


def wrap(text: str, width: int = 18) -> list[str]:
    return textwrap.wrap(text, width, max_lines=2, placeholder="…")


def layout(model: dict, box: tuple[int, int, int, int], labels: dict[str, str]) -> Layout:
    """Graphviz (dot, top to bottom) layout of the final model: labelled boxes, parallel edges merged into one,
    self-loops left out. Edge labels are placed by us at each curve's midpoint, which keeps dot's layout compact."""
    x0, y0, x1, y1 = box
    groups: dict[tuple[str, str], list[str]] = {}
    for t in model["transitions"]:
        if t["src"] != t["dst"]:
            groups.setdefault((t["src"], t["dst"]), []).append(t["input"])
    lines = {st["id"]: [st["id"]] + wrap(labels.get(st["id"], ""), 24) for st in model["states"]}
    dot = ["digraph g {", "graph [rankdir=TB, nodesep=0.22, ranksep=0.32];",
           'node [shape=box, style=rounded, fontname="DejaVu Sans", fontsize=11, margin="0.07,0.03"];']
    for sid, ls in lines.items():
        dot.append(f'{sid} [label="' + "\\n".join(ls) + '"];')  # dot's line break inside a label
    dot += [f"{a} -> {b};" for a, b in groups]
    dot.append("}")
    plain = subprocess.run(["dot", "-Tplain"], input="\n".join(dot), capture_output=True, text=True,
                           check=True).stdout
    gw = gh = 1.0
    nodes_in, edges_in = {}, {}
    for line in plain.splitlines():
        parts = shlex.split(line)
        if parts[0] == "graph":
            gw, gh = float(parts[2]), float(parts[3])
        elif parts[0] == "node":
            nodes_in[parts[1]] = tuple(float(v) for v in parts[2:6])
        elif parts[0] == "edge":
            n = int(parts[3])
            edges_in[(parts[1], parts[2])] = [(float(parts[4 + 2 * i]), float(parts[5 + 2 * i])) for i in range(n)]
    s = min((x1 - x0) / gw, (y1 - y0) / gh)  # px per inch
    ox, oy = x0 + ((x1 - x0) - gw * s) / 2, y0 + ((y1 - y0) - gh * s) / 2

    def tx(px, py):
        return ox + px * s, oy + (gh - py) * s

    nodes = {k: (*tx(x, y), w * s / 2, h * s / 2) for k, (x, y, w, h) in nodes_in.items()}
    edges = {}
    for key, pts in edges_in.items():
        pts = [tx(*p) for p in pts]
        curve = bezier(pts)
        mid = curve[len(curve) // 2]
        edges[key] = {"pts": pts, "label": (", ".join(sorted(set(groups[key]))), *mid)}
    pt = s / 72  # px per point
    # Pillow draws DejaVu a little wider than dot measures it: shrink slightly so text stays inside its box
    size = round(11 * pt * 0.9)
    return Layout(nodes, edges, font("DejaVuSans.ttf", size), font("DejaVuSans-Bold.ttf", size),
                  font("DejaVuSans.ttf", round(10 * pt * 0.95)), lines)


def bezier(pts: list[tuple[float, float]], steps: int = 14) -> list[tuple[float, float]]:
    out = [pts[0]]
    for i in range(0, len(pts) - 3, 3):
        p0, p1, p2, p3 = pts[i:i + 4]
        for k in range(1, steps + 1):
            t = k / steps
            a, b, c, d = (1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t ** 3
            out.append((a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0], a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1]))
    return out


# -- frame state ------------------------------------------------------------------------------------------------------
@dataclass
class Frame:
    log: list[tuple[str, str, bool]] = field(default_factory=list)  # (text, colour, bold)
    phase: str = ""
    stats: str = ""
    visible: set[str] = field(default_factory=set)
    edges: set[tuple[str, str]] = field(default_factory=set)
    wrong: set[tuple[str, str]] = field(default_factory=set)
    hl_edges: list[tuple[str, str]] = field(default_factory=list)
    hl_nodes: list[str] = field(default_factory=list)
    hl_loops: list[tuple[str, str]] = field(default_factory=list)  # (state, input) self-loop steps on a path
    ghosts: set[str] = field(default_factory=set)  # states a counterexample reveals, not yet in the hypothesis
    info: list[tuple[str, list[str]]] = field(default_factory=list)  # shown while there is no graph yet
    intro: list[str] = field(default_factory=list)  # opening text: what is being learned
    hl_colour: str = AMBER
    caption: str = ""
    duration: float = 1.0
    labels: dict[str, str] = field(default_factory=dict)

    def copy(self, **kw) -> Frame:
        f = copy.deepcopy(self)
        for k, v in kw.items():
            setattr(f, k, v)
        return f


def draw(frame: Frame, lay: Layout, title: str) -> Image.Image:
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    # log panel
    d.rectangle([0, 0, LEFT, H], fill=PANEL)
    d.text((28, 26), "otchri", font=F_HEAD, fill=INK)
    d.text((28 + d.textlength("otchri", font=F_HEAD) + 12, 33), "agent session", font=F_SUB, fill=MUTED)
    y, line_h, max_lines = 84, 26, 27
    for text, colour, bold in frame.log[-max_lines:]:
        d.text((28, y), text, font=F_LOG_B if bold else F_LOG, fill=colour)
        y += line_h
    # graph header
    d.text((LEFT + 32, 26), title, font=F_HEAD, fill=INK)
    d.text((LEFT + 32, 62), frame.phase, font=F_SUB, fill=MUTED)
    if frame.stats:
        tw = d.textlength(frame.stats, font=F_SUB)
        d.text((W - 32 - tw, 62), frame.stats, font=F_SUB, fill=INK)
    d.line([LEFT + 32, 94, W - 32, 94], fill=RULE, width=1)
    if not frame.visible and frame.intro:
        y = 136
        for i, text in enumerate(frame.intro):
            f = F_INTRO_B if i == 0 else F_INTRO
            for line in textwrap.wrap(text, 62):
                d.text((LEFT + 32, y), line, font=f, fill=INK if i == 0 else "#3d434d")
                y += 32
            y += 18
    if not frame.visible and frame.info:
        y = 130
        for heading, items in frame.info:
            d.text((LEFT + 32, y), heading, font=F_LOG_B, fill=INK)
            y += 30
            x = LEFT + 32
            for item in items:
                tw = d.textlength(item, font=F_LOG) + 22
                if x + tw > W - 32:
                    y += 34
                    x = LEFT + 32
                d.rounded_rectangle([x, y - 4, x + tw - 8, y + 22], radius=6, outline=RULE, width=1, fill=PANEL)
                d.text((x + 7, y), item, font=F_LOG, fill=INK)
                x += tw
            y += 56
    # edges
    hl = set(frame.hl_edges)
    for key in frame.edges:
        if key in lay.edges and key not in hl:
            _edge(d, lay, key, "#a3abb7", 2)
    for a, b in frame.wrong:
        _dashed(d, lay.nodes[a], lay.nodes[b], "#c3c9d2")
    for key in frame.hl_edges:
        if key in lay.edges:
            _edge(d, lay, key, frame.hl_colour, 4)
    # edge labels, then nodes on top
    for key in frame.edges:
        e = lay.edges.get(key)
        if e and e["label"]:
            text, lx, ly = e["label"]
            colour = frame.hl_colour if key in hl else MUTED
            tw = d.textlength(text, font=lay.edge_font)
            fh = lay.edge_font.size
            d.rectangle([lx - tw / 2 - 2, ly - fh / 2 - 1, lx + tw / 2 + 2, ly + fh / 2 + 2], fill=BG)
            d.text((lx - tw / 2, ly - fh / 2 - 1), text, font=lay.edge_font, fill=colour)
    for n in frame.ghosts - frame.visible:  # states a counterexample reveals: dashed outline
        x, y0, hw, hh = lay.nodes[n]
        corners = [(x - hw, y0 - hh), (x + hw, y0 - hh), (x + hw, y0 + hh), (x - hw, y0 + hh)]
        for a, b in zip(corners, corners[1:] + corners[:1], strict=True):
            _dash(d, a, b, frame.hl_colour)
    for n, (x, y0, hw, hh) in lay.nodes.items():
        if n not in frame.visible:
            continue
        on = n in frame.hl_nodes
        d.rounded_rectangle([x - hw, y0 - hh, x + hw, y0 + hh], radius=7, fill=BG,
                            outline=frame.hl_colour if on else INK, width=4 if on else 2)
        lines = lay.lines[n] if n in frame.labels else [n]
        fh = lay.node_font.size + 2
        ty = y0 - fh * len(lines) / 2
        for i, text in enumerate(lines):
            f = lay.node_font_bold if i == 0 else lay.node_font
            tw = d.textlength(text, font=f)
            d.text((x - tw / 2, ty + i * fh), text, font=f, fill=INK if i == 0 else "#3d434d")
    loops: dict[str, list[str]] = {}
    for n, a in frame.hl_loops:
        loops.setdefault(n, [])
        if a not in loops[n]:
            loops[n].append(a)
    for n, inputs in loops.items():
        if n not in lay.nodes:
            continue
        x, y0, hw, hh = lay.nodes[n]
        cx, cy, r = x + hw + 12, y0 - hh + 4, 11
        d.arc([cx - r, cy - r, cx + r, cy + r], start=110, end=420, fill=frame.hl_colour, width=3)
        d.polygon([(cx - r * 0.35, cy + r * 0.95), (cx - r * 0.35 - 7, cy + r * 0.95 - 6),
                   (cx - r * 0.35 - 7, cy + r * 0.95 + 6)], fill=frame.hl_colour)
        text = ", ".join(inputs)
        d.text((cx + r + 4, cy - 9), text, font=F_SUB, fill=frame.hl_colour)
    if "s0" in frame.visible:
        x, y0, hw, _ = lay.nodes["s0"]
        d.polygon([(x - hw - 2, y0), (x - hw - 14, y0 - 6), (x - hw - 14, y0 + 6)], fill=INK)
    if frame.caption:
        tw = d.textlength(frame.caption, font=F_SUB)
        d.text((LEFT + (W - LEFT - tw) / 2, H - 40), frame.caption, font=F_SUB, fill=frame.hl_colour)
    return img


def _edge(d: ImageDraw.ImageDraw, lay: Layout, key, colour: str, width: int) -> None:
    pts = bezier(lay.edges[key]["pts"])
    d.line(pts, fill=colour, width=width, joint="curve")
    (ax, ay), (bx, by) = pts[-2], pts[-1]
    ang = math.atan2(by - ay, bx - ax)
    tip = (bx + 9 * math.cos(ang), by + 9 * math.sin(ang))
    left = (bx + 6 * math.cos(ang + 2.2), by + 6 * math.sin(ang + 2.2))
    right = (bx + 6 * math.cos(ang - 2.2), by + 6 * math.sin(ang - 2.2))
    d.polygon([tip, left, right], fill=colour)


def _dashed(d, a, b, colour) -> None:
    """A guessed transition that the final model does not have: dashed, between box borders."""
    ang = math.atan2(b[1] - a[1], b[0] - a[0])

    def border(n, sign):
        x, y, hw, hh = n
        c, s_ = math.cos(ang), math.sin(ang)
        k = min(hw / abs(c) if c else 1e9, hh / abs(s_) if s_ else 1e9)
        return x + sign * k * c, y + sign * k * s_

    _dash(d, border(a, 1), border(b, -1), colour)


def _dash(d, a, b, colour, dash: float = 6) -> None:
    """A dashed straight line from ``a`` to ``b``."""
    (sx, sy), (ex, ey) = a, b
    n = max(1, int(math.hypot(ex - sx, ey - sy) / dash))
    for i in range(0, n, 2):
        t0, t1 = i / n, min(1, (i + 1) / n)
        d.line([(sx + (ex - sx) * t0, sy + (ey - sy) * t0), (sx + (ex - sx) * t1, sy + (ey - sy) * t1)],
               fill=colour, width=2)


# -- timeline from the event log -----------------------------------------------------------------------------------
def _arrow(word: list[str]) -> str:
    return " → ".join(word)


def _clip(text: str, n: int = 50) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def _result(ev: dict) -> dict | str:
    res = ev["data"].get("result")
    if isinstance(res, str):
        try:
            return json.loads(res)
        except json.JSONDecodeError:
            return res
    return res


def _args(data: dict) -> dict:
    """A logged tool call's arguments (long ones are logged as a truncated string)."""
    return data["args"] if isinstance(data.get("args"), dict) else {}


def _plain(pattern: str | None) -> str:
    """A property regex as words: '^confirm / 200' -> 'confirm / 200'."""
    return re.sub(r"[\^$\\()|?*+]", " ", pattern or "").replace("  ", " ").strip()


def property_findings(events: list[dict]) -> list[tuple[str, list[str]]]:
    """Violated properties the agent checked, as (title, witness word), deduplicated by witness."""
    out, seen = [], set()
    for ev in events:
        d = ev["data"]
        if ev["kind"] != "tool" or d["name"] != "check_property" or not d["ok"]:
            continue
        res = _result(ev)
        if not isinstance(res, dict) or res.get("holds", True):
            continue
        word = res["witness"]["word"]
        if tuple(word) in seen:
            continue
        seen.add(tuple(word))
        args = _args(d)
        kind = args.get("kind")
        last = res["witness"]["steps"][-1]
        first_word = (_plain(args.get("requires")) or _plain(args.get("trigger")) or "?").split()[0]
        if kind == "requires":
            title = f"{last['input']} succeeds without {first_word}"
        elif kind == "absent_after":
            title = f"{last['input']} still succeeds after {first_word}"
        else:
            title = f"{last['input']} / {last['output']} is reachable"
        out.append((title, word))
    return out


NO_HIGHLIGHT = {"hl_edges": [], "hl_nodes": [], "hl_loops": []}


def timeline(events: list[dict], final: dict, findings: list[tuple[str, list[str]]],
             intro: list[str] | None = None) -> list[Frame]:
    frames: list[Frame] = []
    # jobs that only re-confirm the previous model with a larger budget are shown as one line
    recheck, last_states = set(), None
    for ev in events:
        d = ev["data"]
        if ev["kind"] == "learning" and d["type"] == "final":
            if last_states == d["states"]:
                recheck.add(d["job"])
            last_states = d["states"]
    if intro:
        frames.append(Frame(phase="the task", intro=intro, duration=5.0))
    cur = Frame(phase="the agent reads the API description and writes an adapter", duration=1.2)
    frames.append(cur)
    mapper_n, adapter_n, learned = 0, 0, False

    def push(**kw):
        nonlocal cur
        cur = cur.copy(**kw)
        frames.append(cur)

    def log(text, colour=INK, bold=False, duration=0.8, **kw):
        push(log=cur.log + [(_clip(text), colour, bold)], duration=duration, **kw)

    last_tool = None
    for ev in events:
        kind, data = ev["kind"], ev["data"]
        if kind == "scenarios":
            n = len(data["scenarios"])
            log(f"scenarios  {n} proposed by the agent", BLUE, True,
                phase="the agent proposes risky input sequences to test")
            first = data["scenarios"][-1].get("rationale") or " ".join(data["scenarios"][-1]["inputs"])
            log(f"  e.g. {first}", MUTED)
            continue
        if kind == "labels":
            push(labels=dict(data["labels"]), duration=1.2, phase="the agent names the states")
            continue
        if kind == "learning" and data.get("job") in recheck:
            if data["type"] == "final":
                log(f"  ✓ larger budget: still {data['states']} states, stable", GREEN, duration=1.2)
            continue
        if kind == "tool":
            name = data["name"]
            if name in ("playbook", "adapter_contract", "mapper_contract", "job_status", "budget_status",
                        "list_runs", "get_run", "observations", "set_budget", "start_learning", "stop_job"):
                continue
            res = _result(ev)
            if not data["ok"]:
                log(f"  ✗ {name}: {data.get('error', '')}", RED, duration=1.2)
                continue
            if name == "load_adapter":
                adapter_n += 1
                n = len(res["inputs"]) if isinstance(res, dict) else "?"
                inputs = sorted(res["inputs"]) if isinstance(res, dict) else []
                log(f"adapter v{adapter_n}  ·  {n} abstract inputs", BLUE, True,
                    phase="the agent writes an adapter: abstract inputs → HTTP requests",
                    info=[("abstract inputs (agent's adapter)", inputs)])
            elif name == "validate_adapter":
                ok = '"all_ok": true' in json.dumps(res)
                log("  validate  ✓ every input works" if ok else "  validate  ✗ some inputs fail", GREEN if ok else RED)
            elif name == "probe_volatility":
                text = json.dumps(res)
                paths = sorted({p.split(".")[-1] for p in re.findall(r'"((?:body|headers)\.[\w.\[\]-]+)": \[', text)})
                log("probe  same word, repeated", BLUE, True, phase="which fields change between identical runs?")
                if paths:
                    log(f"  volatile: {', '.join(paths[:4])}{'…' if len(paths) > 4 else ''}", MUTED)
            elif name == "set_mapper":
                mapper_n += 1
                if isinstance(res, dict) and "distinct_outputs" in res:
                    c = res.get("conflicts", 0)
                    log(f"mapper v{mapper_n}  ·  {res['distinct_outputs']} output symbols", BLUE, True,
                        phase="the agent writes a mapper: responses → abstract outputs",
                        info=cur.info[:1] + [("output symbols (agent's mapper)", sorted(res.get("outputs", {})))])
                    if c:
                        log(f"  {c} conflict(s) in stored traces", RED)
                else:
                    log(f"mapper v{mapper_n}", BLUE, True)
            elif name == "run_word" and isinstance(res, dict):
                word = [s["input"] for s in res.get("steps", [])]
                if learned:
                    log(f"  replayed on the real system ({len(word)} inputs) ✓", INK)
                elif last_tool != "run_word":
                    log(f"explore  {_arrow(word)}", MUTED)
            elif name in ("shortest_path", "model_query") and isinstance(res, dict) and res.get("steps"):
                word = [s["input"] for s in res["steps"]]
                log(f"ask model  {_arrow(word[-3:])}", INK,
                    phase="the agent queries the learned model")
                log(f"  ⇒ {res['steps'][-1]['output']}", MUTED)
            elif name == "get_hypothesis" and learned:
                log("read model", INK, phase="the agent reads the learned model")
            elif name == "check_property" and isinstance(res, dict):
                args = _args(data)
                log(f"check  {args.get('kind', '')}: {_plain(args.get('target'))}", INK,
                    phase="the agent checks properties on the model")
                if res.get("holds"):
                    log("  ✓ holds", GREEN)
                else:
                    log(f"  ✗ violated, by a sequence of {len(res['witness']['word'])} inputs", RED)
            last_tool = name
        elif kind == "learning":
            t = data["type"]
            if t == "started":
                p = data["params"]
                log(f"learn  {p['algorithm'].upper()} + random W-method", BLUE, True,
                    phase="active automata learning (AALpy)", **NO_HIGHLIGHT, visible=set(),
                    edges=set(), wrong=set(), caption="")
            elif t == "hypothesis":
                vis, edges, wrong = project_hypothesis(data["model"], final)
                log(f"  round {data['round']}: hypothesis with {data['states']} states", INK, duration=0.9,
                    visible=vis, edges=edges, wrong=wrong, **NO_HIGHLIGHT, caption="", ghosts=set(),
                    stats=f"round {data['round']}  ·  {data['states']} states  ·  {data['queries']} queries",
                    phase="hypothesis: what the learner believes so far")
            elif t == "counterexample":
                hl, nodes = path_on(final, data["cex"])
                src = data.get("oracle", "")
                who = ("agent's scenario" if src.startswith("scenario:") else
                       "walk from a scenario" if src.startswith("scenario-seeded") else "random W-method")
                tail = _clip(_arrow(data["cex"][-3:]), 60)
                log(f"    counterexample from {who}", AMBER, duration=0.9, hl_edges=hl, hl_nodes=nodes[-1:],
                    hl_colour=AMBER, ghosts=set(nodes) - cur.visible, caption=f"system disagrees after: {tail}")
            elif t == "refinement":
                rep = data["report"]
                paths = [x["path"].split(".")[-1] for x in rep.get("raw_diff") or []]
                if not paths:
                    paths = [x["path"].split(".")[-1] for e in rep.get("examples", []) for x in e["raw_diff"]]
                what = ", ".join(sorted(set(paths))[:3])
                log(f"  ✗ abstraction breaks: {rep['kind'].replace('_', ' ')}", RED, True, duration=1.6,
                    phase="refinement: the server shows the agent the concrete evidence",
                    caption=f"differing fields: {what}" if what else "", hl_colour=RED, **NO_HIGHLIGHT)
            elif t == "final":
                learned = True
                vis, edges, wrong = project_hypothesis(data["model"], final)
                log(f"  ✓ model learned  ·  {data['states']} states", GREEN, True, duration=2.0, visible=vis,
                    ghosts=set(),
                    edges=edges, wrong=set(), **NO_HIGHLIGHT, caption="",
                    stats=f"{data['states']} states  ·  {data['queries']} queries",
                    phase="the learned state machine")
    # findings: trace each violating input sequence on the final model
    for title, word in findings:
        log(f"finding: {title}", RED, True, duration=0.8, **NO_HIGHLIGHT, hl_colour=RED,
            phase="findings, each a reproducible input sequence", caption=title)
        outs = run_model(final, word)["steps"]
        states = [final["initial"]] + [st["state"] for st in outs]
        for i in range(1, len(word) + 1):
            hl, loops = _path(states[:i + 1], word[:i])
            push(hl_edges=hl, hl_nodes=[states[i]], hl_loops=loops, duration=0.4)
        push(duration=1.4, caption=f"{_arrow(word[-2:])}  ⇒  {outs[-1]['output']}")
        log(f"  {_arrow(word)}" if len(_arrow(word)) <= 44 else f"  …{_arrow(word[-4:])}", MUTED, duration=0.6)
        log(f"  ⇒ {outs[-1]['output']}", RED, duration=1.0)
    cur.duration = 5.0
    return frames


def project_hypothesis(hyp: dict, final: dict) -> tuple[set[str], set[tuple[str, str]], set[tuple[str, str]]]:
    """Place a hypothesis on the final model: each hypothesis state at the final state its access word reaches."""
    image = {}
    for st in hyp["states"]:
        try:
            steps = run_model(final, st["access"])["steps"]
        except ValueError:
            continue
        image[st["id"]] = steps[-1]["state"] if steps else final["initial"]
    final_edges = {(t["src"], t["dst"]) for t in final["transitions"] if t["src"] != t["dst"]}
    edges, wrong = set(), set()
    for t in hyp["transitions"]:
        if t["src"] not in image or t["dst"] not in image:
            continue
        s, d = image[t["src"]], image[t["dst"]]
        if s == d:
            continue
        (edges if (s, d) in final_edges else wrong).add((s, d))
    return set(image.values()), edges, wrong


def path_on(final: dict, word: list[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """The edges a word takes through the final model, and the states it visits."""
    states = [final["initial"]] + [st["state"] for st in run_model(final, word)["steps"]]
    return _path(states, word)[0], states


def _path(states: list[str], word: list[str]) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Moves between states, and self-loop steps as (state, input), along visited ``states``."""
    edges = [(a, b) for a, b in zip(states, states[1:], strict=False) if a != b]
    loops = [(states[i], a) for i, a in enumerate(word) if states[i] == states[i + 1]]
    return edges, loops


def render(frames: list[Frame], lay: Layout, title: str, out: Path, dump: Path | None = None) -> Image.Image:
    """Draw every frame once into the GIF (and as PNGs into ``dump``); returns the last frame."""
    last = draw(frames[-1], lay, title)
    palette_src = last.quantize(colors=64, method=Image.Quantize.MEDIANCUT)
    if dump:
        dump.mkdir(parents=True, exist_ok=True)
    quant = []
    for i, f in enumerate(frames):
        im = last if i == len(frames) - 1 else draw(f, lay, title)
        if dump:
            im.save(dump / f"{i:03d}.png")
        quant.append(im.quantize(palette=palette_src, dither=Image.Dither.NONE))  # full RGB frames are not kept
    durations = [int(f.duration * 1000) for f in frames]
    out.parent.mkdir(parents=True, exist_ok=True)
    quant[0].save(out, save_all=True, append_images=quant[1:], duration=durations, loop=0, optimize=True,
                  disposal=1)
    return last


SHOP_INTRO = [
    "The target: a small web shop REST API with login, a cart, checkout, payment, cancel and confirm.",
    "Claude Code gets only the shop's OpenAPI description, a test account and the Otchri MCP server.",
    "It writes the adapter and mapper, then Otchri learns the API's state machine with AALpy: which "
    "requests succeed after which others. The agent then checks properties on the learned model, such as "
    "'an order is confirmed only after payment', and replays each violation on the real shop.",
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--title", default="learning a web shop API")
    ap.add_argument("--finding", action="append", default=[], help="'title=input,input,...'")
    ap.add_argument("--intro", action="append", default=[],
                    help="opening text, one paragraph per flag; the first is shown in bold")
    ap.add_argument("--frames", type=Path, help="also write the last frame as PNG here")
    ap.add_argument("--dump", type=Path, help="also write every frame as PNG into this directory")
    args = ap.parse_args()
    store = TraceStore(args.project / "otchri.sqlite")
    events = store.events()
    finals = [e["data"]["model"] for e in events if e["kind"] == "learning" and e["data"]["type"] == "final"]
    if not finals:
        raise SystemExit("no finished learning job in this project")
    final = finals[-1]
    findings = [(title, word.split(",")) for title, _, word in (f.partition("=") for f in args.finding)]
    findings = findings or property_findings(events)
    labels = {}
    for e in events:
        if e["kind"] == "labels":
            labels = e["data"]["labels"]
    lay = layout(final, (LEFT + 40, 112, W - 40, H - 58), labels)
    frames = timeline(events, final, findings, args.intro or SHOP_INTRO)
    last = render(frames, lay, args.title, args.out, args.dump)
    if args.frames:
        last.save(args.frames)
    print(f"{len(frames)} frames, {sum(f.duration for f in frames):.1f}s -> {args.out} "
          f"({args.out.stat().st_size // 1024} KiB)")


if __name__ == "__main__":
    main()
