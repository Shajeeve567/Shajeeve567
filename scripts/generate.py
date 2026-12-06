"""Pixel Studio: draws an animated pixel-art profile for a GitHub README.

Run by a GitHub Action on a schedule. Each run:
  1. fetches your GitHub data (GraphQL + REST) and the local weather,
  2. normalises everything into one plain dict (`data`),
  3. renders that dict into SVG files in assets/.

Splitting "fetch" from "render" means you can test the drawing offline:
    python scripts/generate.py --sample scripts/sample_data.json

Only the standard library is needed. Pillow is optional (pixelated avatar).
"""

import argparse
import datetime as dt
import hashlib
import html
import io
import json
import math
import os
import textwrap
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

# ------------------------------------------------------------------ config
USERNAME = os.environ.get("GH_USERNAME", "Shajeeve567")
SIGN_TEXT = "SHAJ"                      # text on the wall sign
CITY, LAT, LON = "NEGOMBO", 7.21, 79.84  # weather location
TZ = "Asia/Colombo"
FEATURED = []          # repo names to show; empty = your pinned repos
OUT = Path(__file__).resolve().parent.parent / "assets"

MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,'Liberation Mono',monospace"
BG, CARD, BORDER = "#0d1117", "#161b22", "#30363d"
TEXT, MUTED, GREEN = "#e6edf3", "#8b949e", "#3fb950"

# ================================================================== FETCH

def _request(url, body=None):
    headers = {"User-Agent": "pixel-studio", "Accept": "application/vnd.github+json"}
    token = os.environ.get("GH_TOKEN")
    if token and "github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read()


def gql(query, **variables):
    out = json.loads(_request("https://api.github.com/graphql", {"query": query, "variables": variables}))
    if "errors" in out:
        raise RuntimeError(out["errors"])
    return out["data"]


QUERY = """
query($login: String!) {
  user(login: $login) {
    name bio websiteUrl databaseId
    followers { totalCount }
    repositories(ownerAffiliations: OWNER, isFork: false, first: 100,
                 orderBy: {field: PUSHED_AT, direction: DESC}) {
      totalCount
      nodes {
        name description url stargazerCount
        primaryLanguage { name color }
        languages(first: 10, orderBy: {field: SIZE, direction: DESC}) {
          edges { size node { name color } }
        }
      }
    }
    pinnedItems(first: 4, types: REPOSITORY) {
      nodes { ... on Repository { name } }
    }
    contributionsCollection {
      totalCommitContributions
      restrictedContributionsCount
      totalPullRequestContributions
      contributionCalendar { weeks { contributionDays { date contributionCount } } }
    }
  }
}"""

WEATHER_CODES = [  # (codes, kind) from the Open-Meteo WMO table
    ({0, 1}, "clear"), ({2, 3, 45, 48}, "clouds"),
    ({95, 96, 99}, "storm"),
]


def fetch_weather():
    url = (f"https://api.open-meteo.com/v1/forecast?latitude={LAT}&longitude={LON}"
           f"&current=temperature_2m,weather_code,is_day&timezone={TZ}")
    try:
        cur = json.loads(_request(url))["current"]
    except Exception as e:                      # weather is decoration: never fail the run
        print("weather unavailable:", e)
        return {"kind": "clouds", "temp": None, "is_day": None}
    kind = next((k for codes, k in WEATHER_CODES if cur["weather_code"] in codes), "rain")
    return {"kind": kind, "temp": round(cur["temperature_2m"]), "is_day": bool(cur["is_day"])}


def fetch_avatar(user_id):
    """16x16 avatar as a list of 256 hex colours, or None without Pillow."""
    try:
        from PIL import Image
        raw = _request(f"https://avatars.githubusercontent.com/u/{user_id}?s=64")
        img = Image.open(io.BytesIO(raw)).convert("RGB").resize((16, 16), Image.NEAREST)
        return ["#%02x%02x%02x" % p for p in img.getdata()]
    except Exception as e:
        print("avatar skipped:", e)
        return None


def fetch_commits(repos, limit=10):
    """Your latest commit messages across the 3 most recently pushed repos."""
    log = []
    for repo in repos[:3]:
        url = f"https://api.github.com/repos/{USERNAME}/{repo['name']}/commits?author={USERNAME}&per_page=6"
        try:
            for c in json.loads(_request(url)):
                log.append((c["commit"]["author"]["date"], repo["name"],
                            c["commit"]["message"].splitlines()[0]))
        except Exception as e:
            print("commits skipped for", repo["name"], e)
    log.sort(reverse=True)                       # newest first across repos
    return [[name, msg] for _, name, msg in log[:limit]]


def fetch_all():
    u = gql(QUERY, login=USERNAME)["user"]
    repos = u["repositories"]["nodes"]
    cc = u["contributionsCollection"]

    # language "weight" = bytes of code across all your repos
    sizes, colors = {}, {}
    for r in repos:
        for e in r["languages"]["edges"]:
            n = e["node"]["name"]
            sizes[n] = sizes.get(n, 0) + e["size"]
            colors[n] = e["node"]["color"] or "#8b949e"

    wanted = FEATURED or [p["name"] for p in u["pinnedItems"]["nodes"]]
    by_name = {r["name"]: r for r in repos}
    picked = [by_name[n] for n in wanted if n in by_name] or \
        sorted(repos, key=lambda r: -r["stargazerCount"])[:4]

    return {
        "login": USERNAME,
        "name": u["name"] or USERNAME,
        "bio": u["bio"] or "",
        "website": u["websiteUrl"],
        "followers": u["followers"]["totalCount"],
        "repo_count": u["repositories"]["totalCount"],
        "stars": sum(r["stargazerCount"] for r in repos),
        "commits": cc["totalCommitContributions"] + cc["restrictedContributionsCount"],
        "prs": cc["totalPullRequestContributions"],
        "calendar": [[d["date"], d["contributionCount"]]
                     for w in cc["contributionCalendar"]["weeks"] for d in w["contributionDays"]],
        "avatar": fetch_avatar(u["databaseId"]),
        "languages": sorted(sizes.items(), key=lambda kv: -kv[1]),
        "lang_colors": colors,
        "projects": [{"name": r["name"], "desc": r["description"] or "", "stars": r["stargazerCount"],
                      "lang": (r["primaryLanguage"] or {}).get("name"), "url": r["url"]} for r in picked[:4]],
        "commit_log": fetch_commits(repos),
        "weather": fetch_weather(),
        "now": dt.datetime.now(ZoneInfo(TZ)).isoformat(timespec="minutes"),
    }

# ================================================================== DRAW HELPERS

# 3x5 pixel font. Each glyph is 5 rows of 3 columns; "#" = lit pixel.
FONT = {
    "A": "### #-# ### #-# #-#", "B": "##- #-# ##- #-# ##-", "C": "### #-- #-- #-- ###",
    "D": "##- #-# #-# #-# ##-", "E": "### #-- ##- #-- ###", "F": "### #-- ##- #-- #--",
    "G": "### #-- #-# #-# ###", "H": "#-# #-# ### #-# #-#", "I": "### -#- -#- -#- ###",
    "J": "--# --# --# #-# ###", "K": "#-# #-# ##- #-# #-#", "L": "#-- #-- #-- #-- ###",
    "M": "#-# ### ### #-# #-#", "N": "##- #-# #-# #-# #-#", "O": "### #-# #-# #-# ###",
    "P": "### #-# ### #-- #--", "Q": "### #-# #-# ### --#", "R": "### #-# ##- #-# #-#",
    "S": "### #-- ### --# ###", "T": "### -#- -#- -#- -#-", "U": "#-# #-# #-# #-# ###",
    "V": "#-# #-# #-# #-# -#-", "W": "#-# #-# ### ### #-#", "X": "#-# #-# -#- #-# #-#",
    "Y": "#-# #-# -#- -#- -#-", "Z": "### --# -#- #-- ###",
    "0": "### #-# #-# #-# ###", "1": "-#- ##- -#- -#- ###", "2": "### --# ### #-- ###",
    "3": "### --# ### --# ###", "4": "#-# #-# ### --# --#", "5": "### #-- ### --# ###",
    "6": "### #-- ### #-# ###", "7": "### --# --# -#- -#-", "8": "### #-# ### #-# ###",
    "9": "### #-# ### --# ###", ":": "--- -#- --- -#- ---", ".": "--- --- --- --- -#-",
    "-": "--- --- ### --- ---", "+": "--- -#- ### -#- ---", "'": "-#- -#- --- --- ---",
    " ": "--- --- --- --- ---", "?": "### --# -## --- -#-",
}


def pixel_text(s, x, y, scale, color, cls=None):
    """Draw text with the 3x5 font. Returns (svg, width)."""
    out, cx = [], x
    c = f' class="{cls}"' if cls else ""
    for ch in s.upper():
        rows = FONT.get(ch, FONT["?"]).split()
        for ry, row in enumerate(rows):
            for rx, bit in enumerate(row):
                if bit == "#":
                    out.append(f'<rect x="{cx + rx * scale}" y="{y + ry * scale}" '
                               f'width="{scale}" height="{scale}" fill="{color}"{c}/>')
        cx += 4 * scale
    return "".join(out), cx - x - scale


def text_width(s, scale):
    return len(s) * 4 * scale - scale


class Scene:
    def __init__(self):
        self.parts = []

    def px(self, x, y, w, h, color, cls=None, extra=""):
        c = f' class="{cls}"' if cls else ""
        self.parts.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="{color}"{c}{extra}/>')

    def raw(self, s):
        self.parts.append(s)

    def open(self, attrs):
        self.parts.append(f"<g {attrs}>")

    def close(self):
        self.parts.append("</g>")


def esc(s):
    return html.escape(s, quote=True)


def svg_doc(w, h, body, css="", pixel=False, scale=1):
    sr = ' shape-rendering="crispEdges"' if pixel else ""
    reduce = "@media (prefers-reduced-motion:reduce){*{animation:none!important}}"
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" '
            f'width="{w * scale}" height="{h * scale}"{sr}>\n<style>{css}{reduce}</style>\n{body}\n</svg>\n')

# ================================================================== THE ROOM

ROOM_CSS = """
.cloud{animation:drift 40s linear infinite}.cloud2{animation-duration:55s;animation-delay:-20s}
@keyframes drift{from{transform:translateX(-30px)}to{transform:translateX(50px)}}
.drop{animation:fall .7s linear infinite}
@keyframes fall{from{transform:translateY(-6px)}to{transform:translateY(34px)}}
.flash{opacity:0;animation:flash 7s steps(1) infinite}
@keyframes flash{0%,90%,94%,100%{opacity:0}91%,95%{opacity:.7}}
.star{animation:tw 3s steps(1) infinite}.t1{animation-delay:-1s}.t2{animation-delay:-2s}
@keyframes tw{50%{opacity:.25}}
.cone{animation:lamp 4s steps(1) infinite}
@keyframes lamp{0%,100%{opacity:1}47%{opacity:.75}50%{opacity:1}}
.scroll{animation:scroll var(--dur) linear infinite}
@keyframes scroll{to{transform:translateY(var(--dist))}}
.cursor{animation:blink 1s steps(1) infinite}@keyframes blink{50%{opacity:0}}
.steam{opacity:0;animation:steam 2.4s steps(4) infinite}.s1{animation-delay:.8s}.s2{animation-delay:1.6s}
@keyframes steam{0%{opacity:0;transform:translateY(0)}25%{opacity:.7}100%{opacity:0;transform:translateY(-6px)}}
.leaf{transform-box:view-box;transform-origin:24px 84px;animation:sway 4s steps(2) infinite}
@keyframes sway{50%{transform:rotate(2deg)}}
.tailA{animation:tailA 3s steps(1) infinite}.tailB{animation:tailB 3s steps(1) infinite}
@keyframes tailA{0%,49%{opacity:1}50%,100%{opacity:0}}@keyframes tailB{0%,49%{opacity:0}50%,100%{opacity:1}}
.breath{animation:breath 3s steps(1) infinite}@keyframes breath{50%{transform:translateY(-1px)}}
.z{opacity:0;animation:z 3s steps(6) infinite}.z2{animation-delay:1.5s}
@keyframes z{0%{opacity:0;transform:translate(0,0)}20%{opacity:1}100%{opacity:0;transform:translate(4px,-10px)}}
.sec{transform-box:view-box;transform-origin:174px 17px;animation:spin 60s steps(60) infinite}
@keyframes spin{to{transform:rotate(360deg)}}
"""


def draw_window(s, weather, night):
    x0, y0, w, h = 14, 16, 40, 32                  # sky area
    s.px(12, 14, 44, 36, "#5a3d2e")                # frame
    sky = {"clear": "#6ec3f0", "clouds": "#8fb3cf", "rain": "#7088a0", "storm": "#4a5568"}[weather]
    if night:
        sky = {"clear": "#0f1838", "clouds": "#1b2440", "rain": "#1a2236", "storm": "#141a2a"}[weather]
    s.raw(f'<clipPath id="sky"><rect x="{x0}" y="{y0}" width="{w}" height="{h}"/></clipPath>')
    s.px(x0, y0, w, h, sky)
    s.px(x0, y0, w, 6, "#ffffff10" if not night else "#00000020")   # top band = depth
    s.open('clip-path="url(#sky)"')
    if night:
        for i, (sx, sy) in enumerate([(18, 20), (24, 27), (31, 21), (46, 30), (20, 38), (40, 42), (49, 22)]):
            s.px(sx, sy, 1, 1, "#ffffff", f"star t{i % 3}")
        if weather == "clear":
            s.px(42, 20, 6, 6, "#f4e9b8"); s.px(45, 20, 3, 3, sky)      # crescent moon
    elif weather == "clear":
        s.px(41, 20, 8, 8, "#ffd35c"); s.px(42, 19, 6, 10, "#ffd35c"); s.px(40, 21, 10, 6, "#ffd35c")
        s.px(43, 21, 2, 2, "#fff3b0")
    if weather != "clear":                           # clouds drift across the glass
        for cls, cx, cy in (("cloud", 16, 20), ("cloud cloud2", 30, 30)):
            s.open(f'class="{cls}"')
            col = "#e8eef4" if not night else "#3a4560"
            s.px(cx, cy + 2, 14, 4, col); s.px(cx + 3, cy, 7, 2, col); s.px(cx + 10, cy + 1, 3, 1, col)
            s.close()
    if weather in ("rain", "storm"):
        for i in range(12):
            dx, delay = 15 + (i * 7) % 39, -(i * 0.13)
            s.px(dx, y0, 1, 3, "#c6d8ea", "drop", f' style="animation-delay:{delay:.2f}s"')
    if weather == "storm":
        s.px(x0, y0, w, h, "#ffffff", "flash")
    s.close()
    s.px(33, 16, 2, 32, "#5a3d2e"); s.px(14, 31, 40, 2, "#5a3d2e")   # glazing bars
    s.px(10, 50, 48, 3, "#7a5640"); s.px(10, 50, 48, 1, "#94694e")    # sill


def draw_clock(s, now):
    cx, cy, r = 174, 17, 9
    for yy in range(-r, r + 1):
        for xx in range(-r, r + 1):
            d = xx * xx + yy * yy
            if d <= r * r:
                s.px(cx + xx, cy + yy, 1, 1, "#2a2a35" if d > (r - 1.3) ** 2 else "#f2efe6")
    for i in range(12):                       # hour ticks
        a = math.radians(i * 30)
        s.px(round(cx + math.sin(a) * 6.5), round(cy - math.cos(a) * 6.5), 1, 1, "#9a948a")
    hour_a = (now.hour % 12 + now.minute / 60) * 30
    min_a = now.minute * 6
    s.raw(f'<rect x="{cx - .5}" y="{cy - 4}" width="1" height="4.5" fill="#2a2a35" transform="rotate({hour_a} {cx} {cy})"/>')
    s.raw(f'<rect x="{cx - .5}" y="{cy - 6}" width="1" height="6.5" fill="#2a2a35" transform="rotate({min_a} {cx} {cy})"/>')
    # second hand: starts at the real second, then ticks once a second
    s.raw(f'<g class="sec" style="animation-delay:-{now.second}s">'
          f'<rect x="{cx - .25}" y="{cy - 7}" width=".5" height="8" fill="#e0566b"/></g>')
    s.px(cx - .5, cy - .5, 1, 1, "#e0566b")


def draw_monitor(s, commit_log):
    s.px(80, 32, 54, 33, "#2b2d3f")
    s.px(82, 34, 50, 29, "#0b0f17")
    s.px(104, 65, 6, 2, "#2b2d3f"); s.px(99, 67, 16, 1, "#2b2d3f")
    s.px(82, 34, 50, 4, "#161b26")                                   # title bar
    for i, c in enumerate(("#ff5f56", "#ffbd2e", "#27c93f")):
        s.px(84 + i * 3, 35, 2, 2, c)
    s.raw(f'<text x="94" y="37.2" font-family="{MONO}" font-size="2.4" fill="#8b949e">git log --oneline</text>')

    # the scrolling log: lines listed twice and moved up by exactly one list height,
    # so the end of the loop looks identical to the start (seamless)
    lines = commit_log or [["", "no public commits yet"]]
    lh, top = 3.4, 41.5
    dist = len(lines) * lh
    s.raw('<clipPath id="scr"><rect x="82" y="38.5" width="50" height="24.5"/></clipPath>')
    s.open('clip-path="url(#scr)"')
    s.open(f'class="scroll" style="--dur:{len(lines) * 2.2:.1f}s;--dist:-{dist:.1f}px"')
    for rep in range(2):
        for i, (repo, msg) in enumerate(lines):
            y = top + (rep * len(lines) + i) * lh
            short = (repo[:12] + ":") if repo else ""
            room = 34 - len(short)
            m = msg if len(msg) <= room else msg[:room - 1] + "…"
            s.raw(f'<text x="84" y="{y:.1f}" font-family="{MONO}" font-size="2.2">'
                  f'<tspan fill="#3fb950">{esc(short)}</tspan><tspan fill="#c9d1d9"> {esc(m)}</tspan></text>')
    s.close(); s.close()
    s.px(84, 60.5, 1.4, 2, "#e6edf3", "cursor")
    s.px(82, 34, 50, 29, "#5b7cfa10")                                 # screen glow


def draw_shelves(s, languages, colors):
    for y in (40, 60):
        s.px(146, y, 40, 2, "#7a5640"); s.px(146, y, 40, 1, "#94694e")
        s.px(149, y + 2, 2, 3, "#5a3d2e"); s.px(181, y + 2, 2, 3, "#5a3d2e")
    total = sum(v for _, v in languages) or 1
    x, shelf_y = 148, 40
    for name, v in languages[:14]:
        bw = 4
        if x + bw > 185:                                  # top shelf full -> next shelf
            if shelf_y == 60:
                break
            x, shelf_y = 148, 60
        bh = 9 + round(7 * (v / total) ** 0.5)            # bigger share = taller book
        col = colors.get(name, "#8b949e")
        s.raw(f'<g><title>{esc(name)}</title>')
        s.px(x, shelf_y - bh, bw, bh, col)
        s.px(x, shelf_y - bh, 1, bh, "#ffffff30")
        s.px(x, shelf_y - bh + 2, bw, 1, "#00000040"); s.px(x, shelf_y - 3, bw, 1, "#00000040")
        s.raw("</g>")
        x += bw + 1
    if shelf_y == 40:                                     # trophy on the empty lower shelf
        s.px(170, 52, 6, 4, "#f2b632"); s.px(169, 52, 1, 2, "#f2b632"); s.px(176, 52, 1, 2, "#f2b632")
        s.px(172, 56, 2, 2, "#d99a1e"); s.px(170, 58, 6, 2, "#8a5a32"); s.px(171, 53, 1, 2, "#fff3b0")


def draw_cat(s):
    s.open('class="breath"')
    s.px(152, 92, 14, 6, "#e8913a"); s.px(153, 91, 12, 1, "#e8913a")
    s.px(154, 93, 2, 4, "#c9752a"); s.px(158, 93, 2, 4, "#c9752a")   # stripes
    s.px(162, 89, 7, 6, "#e8913a")                                     # head
    s.px(162, 88, 2, 1, "#e8913a"); s.px(167, 88, 2, 1, "#e8913a")    # ears
    s.px(164, 92, 2, 1, "#5a3020"); s.px(167, 92, 1, 1, "#5a3020")    # shut eyes
    s.close()
    s.px(147, 95, 6, 2, "#e8913a", "tailA"); s.px(146, 93, 2, 2, "#e8913a", "tailA")
    s.px(147, 96, 6, 2, "#e8913a", "tailB"); s.px(145, 96, 2, 1, "#e8913a", "tailB")
    for cls, zx in (("z", 168), ("z z2", 171)):
        t, _ = pixel_text("Z", zx, 82, 1, "#cdd6f4")
        s.raw(f'<g class="{cls}">{t}</g>')


def draw_plant(s):
    s.open('class="leaf"')
    s.px(23, 66, 2, 18, "#2e7d3a")
    for lx, ly, lw in ((17, 70, 6), (25, 67, 6), (16, 76, 7), (25, 73, 7), (19, 64, 4), (25, 79, 6), (18, 81, 5)):
        s.px(lx, ly, lw, 3, "#3fa34d"); s.px(lx + 1, ly, lw - 2, 1, "#5cc46a")
    s.close()
    s.px(18, 84, 12, 2, "#d97a4a"); s.px(19, 86, 10, 10, "#c0643a"); s.px(19, 86, 2, 10, "#a9542f")


def render_room(d):
    now = dt.datetime.fromisoformat(d["now"])
    w = d["weather"]
    night = (not w["is_day"]) if w.get("is_day") is not None else not (6 <= now.hour < 18)
    s = Scene()
    # wall + floor
    s.px(0, 0, 192, 82, "#1c1f33")
    for x in range(0, 192, 12):
        s.px(x, 0, 6, 82, "#20243c")
    s.px(0, 80, 192, 2, "#2b2640")
    for i, y in enumerate(range(82, 108, 4)):
        s.px(0, y, 192, 4, "#4a3426" if i % 2 else "#553c2b")
        for x in range((i * 23) % 40, 192, 40):
            s.px(x, y, 1, 4, "#3a281d")
    s.px(0, 82, 192, 1, "#6b4b37")

    draw_window(s, w["kind"], night)

    # wall sign
    tw = text_width(SIGN_TEXT, 2)
    sx = 107 - (tw + 8) // 2
    s.px(sx + 4, 3, 1, 3, "#3a2d24"); s.px(sx + tw + 3, 3, 1, 3, "#3a2d24")
    s.px(sx, 6, tw + 8, 16, "#3a2d24"); s.px(sx + 1, 7, tw + 6, 14, "#f2e6c9")
    t, _ = pixel_text(SIGN_TEXT, sx + 4, 9, 2, "#2a2018"); s.raw(t)

    draw_clock(s, now)
    draw_shelves(s, d["languages"], d["lang_colors"])
    draw_plant(s)

    # desk
    s.px(62, 68, 88, 3, "#a8723f"); s.px(62, 68, 88, 1, "#c08850")
    s.px(62, 71, 88, 3, "#6b4426")
    s.px(65, 74, 3, 22, "#5a3920"); s.px(144, 74, 3, 22, "#5a3920")
    s.px(92, 67, 26, 1, "#c9ccd8"); s.px(121, 67, 3, 1, "#c9ccd8")    # keyboard + mouse

    draw_monitor(s, d["commit_log"])

    # desk lamp + its light cone
    s.raw('<linearGradient id="beam" x1="0" y1="0" x2="0" y2="1">'
          '<stop offset="0" stop-color="#ffe9a0" stop-opacity=".8"/>'
          '<stop offset="1" stop-color="#ffd36b" stop-opacity=".32"/></linearGradient>'
          '<polygon class="cone" points="70,55 79,55 92,68 60,68" fill="url(#beam)"/>')
    s.px(62, 68, 28, 1, "#e8b070")                                   # lit patch of desk
    s.px(70, 66, 8, 2, "#3a3a4a"); s.px(73, 55, 1, 11, "#3a3a4a")
    s.px(68, 50, 11, 5, "#e8c040"); s.px(69, 49, 9, 1, "#e8c040"); s.px(68, 50, 11, 1, "#f5d870")

    # mug + steam
    s.px(136, 63, 5, 5, "#e9e9f2"); s.px(141, 64, 1, 2, "#e9e9f2"); s.px(137, 63, 3, 1, "#6b3f22")
    for i in range(3):
        s.px(137 + i, 60, 1, 1, "#ffffffaa", f"steam s{i}")

    # chair (seen from behind) + rug
    s.px(84, 100, 46, 6, "#5b3a5e"); s.px(86, 102, 42, 1, "#7a4f7c")
    s.px(99, 74, 18, 12, "#30304a"); s.px(100, 75, 16, 1, "#3d3d5c")
    s.px(97, 86, 22, 3, "#3d3d5c"); s.px(107, 89, 2, 8, "#26263a")
    s.px(100, 97, 16, 1, "#26263a"); s.px(100, 98, 1, 1, "#111"); s.px(115, 98, 1, 1, "#111")

    draw_cat(s)

    # status tag: city, weather, time
    temp = f"{w['temp']}C " if w.get("temp") is not None else ""
    tag = f"{CITY} {temp}{w['kind'].upper()} {now:%H:%M}"
    t, _ = pixel_text(tag, 4, 103, 1, "#7d6a55"); s.raw(t)

    return svg_doc(192, 108, "\n".join(s.parts), ROOM_CSS, pixel=True, scale=4)

# ================================================================== CARDS

def card(w, h, body, css=""):
    return svg_doc(w, h, f'<rect x=".5" y=".5" width="{w - 1}" height="{h - 1}" rx="6" '
                         f'fill="{CARD}" stroke="{BORDER}"/>\n{body}', css)


def heading(label, x=24, y=30):
    return (f'<text x="{x}" y="{y}" font-family="{MONO}" font-size="12" fill="{GREEN}" '
            f'letter-spacing="2">&gt; {esc(label)}</text>')


def render_header(label):
    w = 760
    css = ".c{animation:b 1.1s steps(1) infinite}@keyframes b{50%{opacity:0}}"
    tx = 26 + 10.2 * (len(label) + 2)
    body = (f'<text x="4" y="24" font-family="{MONO}" font-size="17" fill="{GREEN}" letter-spacing="3">'
            f'&gt; {esc(label)}</text><rect class="c" x="{tx:.0f}" y="10" width="9" height="17" fill="{GREEN}"/>')
    return svg_doc(w, 36, body, css)


def identicon(seed, x, y, cell, bg):
    """GitHub-style 5x5 mirrored identicon, coloured from the repo name hash."""
    h = hashlib.md5(seed.encode()).digest()
    hue = h[0] * 360 // 256
    col = f"hsl({hue},65%,62%)"
    out = [f'<rect x="{x - 4}" y="{y - 4}" width="{cell * 5 + 8}" height="{cell * 5 + 8}" rx="4" fill="{bg}"/>']
    for row in range(5):
        for c in range(3):
            if h[1 + row * 3 + c] % 2:
                for cc in {c, 4 - c}:
                    out.append(f'<rect x="{x + cc * cell}" y="{y + row * cell}" width="{cell}" height="{cell}" fill="{col}"/>')
    return "".join(out)


def render_about(d):
    w, h = 760, 172
    lines = textwrap.wrap(d["bio"], 68)[:3]
    bio = "".join(f'<text x="24" y="{88 + i * 19}" font-family="{MONO}" font-size="13" fill="{MUTED}">{esc(l)}</text>'
                  for i, l in enumerate(lines))
    meta = f'{d["followers"]} followers  ·  {d["repo_count"]} repositories  ·  {d["stars"]} stars'
    body = [heading("ABOUT"),
            f'<text x="24" y="62" font-family="{MONO}" font-size="21" font-weight="700" fill="{TEXT}">{esc(d["name"])}</text>',
            bio,
            f'<text x="24" y="{h - 18}" font-family="{MONO}" font-size="11" fill="#6e7681">{esc(meta)}</text>']
    ax, ay, p = 628, 26, 6.5                                # avatar: 16x16 grid of 6.5px blocks
    body.append(f'<rect x="{ax - 4}" y="{ay - 4}" width="{16 * p + 8}" height="{16 * p + 8}" fill="{BG}" stroke="{BORDER}"/>')
    if d.get("avatar"):
        body.append('<g shape-rendering="crispEdges">' + "".join(
            f'<rect x="{ax + (i % 16) * p}" y="{ay + (i // 16) * p}" width="{p + .05}" height="{p + .05}" fill="{c}"/>'
            for i, c in enumerate(d["avatar"])) + "</g>")
    else:
        body.append(identicon(d["login"], ax + 13, ay + 13, 15, BG))
    return card(w, h, "\n".join(body))


def render_stats(d):
    cal = d["calendar"]
    _, best = streaks(cal)
    tiles = [(str(d["commits"]), "COMMITS"), (str(d["prs"]), "PULL REQS"),
             (str(d["stars"]), "STARS"), (f"{best}D", "BEST STREAK")]
    w, h = 760, 92
    tw = w / 4
    css = ".n{opacity:0;animation:in .6s steps(3) forwards}@keyframes in{to{opacity:1}}"
    body = []
    for i, (val, label) in enumerate(tiles):
        x = i * tw + 26
        t, _ = pixel_text(val, x, 20, 5, TEXT)
        body.append(f'<g class="n" style="animation-delay:{i * .15}s" shape-rendering="crispEdges">{t}</g>')
        body.append(f'<text x="{x}" y="{h - 16}" font-family="{MONO}" font-size="11" fill="{MUTED}" '
                    f'letter-spacing="2">{label}</text>')
        if i:
            body.append(f'<rect x="{i * tw:.0f}" y="18" width="1" height="{h - 36}" fill="{BORDER}"/>')
    return card(w, h, "\n".join(body), css)


def render_project(p, colors):
    w, h = 372, 128
    name = p["name"] if len(p["name"]) <= 26 else p["name"][:25] + "…"
    desc = textwrap.wrap(p["desc"] or "A project in progress.", 40)[:3]
    if len(textwrap.wrap(p["desc"] or "", 40)) > 3:
        desc[-1] = desc[-1][:37] + "…"
    body = [identicon(p["name"], 22, 22, 8, "#1f3a5f"),
            f'<text x="82" y="32" font-family="{MONO}" font-size="13" font-weight="700" fill="{TEXT}">{esc(name)}</text>']
    body += [f'<text x="82" y="{52 + i * 15}" font-family="{MONO}" font-size="10.5" fill="{MUTED}">{esc(l)}</text>'
             for i, l in enumerate(desc)]
    body.append(f'<text x="22" y="{h - 16}" font-family="{MONO}" font-size="11" fill="{GREEN}">★ '
                f'<tspan fill="{MUTED}">{p["stars"]}</tspan></text>')
    if p.get("lang"):
        lw = len(p["lang"]) * 6.6
        body.append(f'<rect x="{w - 30 - lw:.0f}" y="{h - 25}" width="9" height="9" fill="{colors.get(p["lang"], MUTED)}"/>')
        body.append(f'<text x="{w - 16}" y="{h - 16}" text-anchor="end" font-family="{MONO}" '
                    f'font-size="11" fill="{MUTED}">{esc(p["lang"])}</text>')
    return card(w, h, "\n".join(body))


def streaks(cal):
    best = run = 0
    for _, n in cal:
        run = run + 1 if n else 0
        best = max(best, run)
    cur = 0
    days = [n for _, n in cal]
    if days and days[-1] == 0:           # today isn't over yet: don't break the streak on it
        days = days[:-1]
    for n in reversed(days):
        if not n:
            break
        cur += 1
    return cur, best


def render_activity(d):
    cal = d["calendar"]
    weeks_shown = 34
    # pad the front so the first column starts on a Sunday, like GitHub's graph
    first = dt.date.fromisoformat(cal[0][0])
    pad = (first.weekday() + 1) % 7
    cells = [None] * pad + [n for _, n in cal]
    cols = [cells[i:i + 7] for i in range(0, len(cells), 7)][-weeks_shown:]
    levels = ["#21262d", "#0e4429", "#006d32", "#26a641", "#39d353"]
    peak = max([n for _, n in cal] + [1])

    def lvl(n):
        if not n:
            return 0
        return min(4, 1 + int(3 * (n / peak) ** 0.5))     # sqrt so one huge day doesn't wash out the rest

    css = ".col{opacity:0;animation:in .4s steps(2) forwards}@keyframes in{to{opacity:1}}"
    body = [heading("ACTIVITY")]
    gx, gy, cs = 24, 48, 13
    body.append('<g shape-rendering="crispEdges">')
    for ci, col in enumerate(cols):
        body.append(f'<g class="col" style="animation-delay:{ci * .03:.2f}s">')
        for ri, n in enumerate(col):
            if n is not None:
                body.append(f'<rect x="{gx + ci * cs}" y="{gy + ri * cs}" width="10" height="10" fill="{levels[lvl(n)]}"/>')
        body.append("</g>")
    body.append("</g>")
    cur, best = streaks(cal)
    total = sum(n for _, n in cal)
    sx = gx + weeks_shown * cs + 40
    for i, (label, val) in enumerate((("CURRENT STREAK", f"{cur} days"), ("BEST STREAK", f"{best} days"),
                                       ("PAST YEAR", f"{total}"))):
        y = 56 + i * 38
        body.append(f'<text x="{sx}" y="{y}" font-family="{MONO}" font-size="9" fill="#6e7681" letter-spacing="1.5">{label}</text>')
        body.append(f'<text x="{sx}" y="{y + 19}" font-family="{MONO}" font-size="17" font-weight="700" fill="{TEXT}">{val}</text>')
    return card(760, 160, "\n".join(body), css)

# ================================================================== MAIN

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", help="render from a saved JSON file instead of the API")
    args = ap.parse_args()
    d = json.load(open(args.sample)) if args.sample else fetch_all()

    OUT.mkdir(exist_ok=True)
    files = {
        "room.svg": render_room(d),
        "about.svg": render_about(d),
        "stats.svg": render_stats(d),
        "activity.svg": render_activity(d),
        "h-projects.svg": render_header("PROJECTS"),
    }
    for i, p in enumerate(d["projects"][:4]):
        files[f"project-{i}.svg"] = render_project(p, d["lang_colors"])
    for name, svg in files.items():
        (OUT / name).write_text(svg, encoding="utf-8")
    # project links change with your pins, so the README block is regenerated too
    write_readme(d)
    print("wrote", ", ".join(files))


def write_readme(d):
    readme = OUT.parent / "README.md"
    cards = []
    for i, p in enumerate(d["projects"][:4]):
        cards.append(f'<a href="{p["url"]}"><img src="assets/project-{i}.svg" width="49%" alt="{esc(p["name"])}"/></a>')
    block = "\n".join(cards[j] + (" " if j % 2 == 0 else "<br/>") for j in range(len(cards)))
    start, end = "<!-- projects:start -->", "<!-- projects:end -->"
    text = readme.read_text(encoding="utf-8")
    if start in text and end in text:
        head, rest = text.split(start, 1)
        _, tail = rest.split(end, 1)
        readme.write_text(f"{head}{start}\n<p align=\"center\">\n{block}\n</p>\n{end}{tail}", encoding="utf-8")


if __name__ == "__main__":
    main()
