# -*- coding: utf-8 -*-
"""「鹈鹕夜骑」动态版 v4：视差滚动 + 蹬踏同步（纯标准库，零依赖）。

相对 v3 的关键升级：v3 只有原地蹬踏、轮子转、围巾飘，画面没有前进感。
v4 让整条街向后滚动，并按距离远近分档减速形成视差（近快远慢）：
  路面标线 160px/0.50s、车轮 314px周长/0.98s、近景灯柱树 640px/2.0s、
  中景楼群 640px/5.0s、远景城市 640px/11.0s。
基准地面速度 V=320px/s，车轮周期由周长与 V 反推，与路面标线速度严格一致。

用法: python pelican-night-ride-v4.py  ->  pelican-night-ride-v4.svg
"""
import random
from pathlib import Path

random.seed(20261204)
W, H = 640, 480
V = 320.0                       # 地面基准速度 px/s

SKY = ["#070b1c", "#111d3e", "#1d3054", "#2a4468"]
CITY, CITY_FAR = "#0f1830", "#15203a"
MOON, FRAME = "#fbf2c4", "#b9c4d6"
TIRE, BODY, BODY_SH = "#2b3140", "#f8f4e9", "#ded5be"
BEAK, POUCH_A, POUCH_B = "#e79f43", "#f8c47e", "#e09a3f"
HELMET, SCARF, LINE, LIGHT = "#4fa3d1", "#c8504a", "#c9cda8", "#ffe9a0"

RA, FA = (238, 398), (466, 398)      # 后轮轴 / 前轮轴
WR = 50                              # 轮半径
BB, SEAT, HT, HB = (362, 400), (310, 318), (452, 306), (448, 330)
CRANK_R, CRANK_DUR = 26, 1.35        # 曲柄半径 / 蹬踏周期
WHEEL_DUR = round(2 * 3.14159 * WR / V, 3)   # ≈0.982s，与地面速度严格对应
PED = [(BB[0], BB[1] - CRANK_R), (BB[0] + CRANK_R, BB[1]),
       (BB[0], BB[1] + CRANK_R), (BB[0] - CRANK_R, BB[1])]


def leg_path(hip, phase_offset):
    """踏板一圈的腿两段路径关键帧（hip→膝→脚），与曲柄同周期。"""
    pts = []
    for i in range(5):
        px, py = PED[(i + phase_offset) % 4]
        knee = (hip[0] + 18 + (px - hip[0]) * 0.18,
                (hip[1] + py) / 2 - 16 + (py - BB[1]) * 0.25)
        pts.append(f"M{hip[0]} {hip[1]} L{knee[0]:.1f} {knee[1]:.1f} L{px} {py}")
    return ";".join(pts)


def leg(hip, offset, color, outline, w=9):
    d = leg_path(hip, offset)
    first = d.split(";")[0]
    return f'''<g fill="none" stroke-linecap="round" stroke-linejoin="round">
        <path d="{first}" stroke="{outline}" stroke-width="{w+4}">
          <animate attributeName="d" dur="{CRANK_DUR}s" repeatCount="indefinite" values="{d}"/>
        </path>
        <path d="{first}" stroke="{color}" stroke-width="{w}">
          <animate attributeName="d" dur="{CRANK_DUR}s" repeatCount="indefinite" values="{d}"/>
        </path>
      </g>'''


def stars(n=72):
    out = []
    for _ in range(n):
        x, y = random.uniform(0, W), random.uniform(0, 250)
        o = max(0.12, 1.0 - y / 320.0) * random.uniform(0.55, 1.0)
        r = random.choice([0.8, 1.0, 1.2, 1.6, 2.0]) * (0.65 + o * 0.55)
        d = round(random.uniform(2.2, 5.2), 2)
        out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r:.1f}" fill="#fff" opacity="{o:.2f}">'
                   f'<animate attributeName="opacity" values="{o:.2f};{o*0.22:.2f};{o:.2f}" dur="{d}s" repeatCount="indefinite"/></circle>')
    return "\n      ".join(out)


def city_tile(tw, top_base, hmin, hmax, fill, win_chance, win_off):
    """生成一块宽 tw 的城市瓦片：楼体 + 零星亮窗（窗色 #f7d154）。"""
    out, x = [], 0.0
    while x < tw - 6:
        w = min(random.uniform(30, 62), tw - x)
        h = random.uniform(hmin, hmax)
        top = top_base - h
        out.append(f'<rect x="{x:.1f}" y="{top:.1f}" width="{w:.1f}" height="{h + 26:.1f}" fill="{fill}"/>')
        gx = x + win_off
        while gx < x + w - 8:
            gy = top + 12
            while gy < top_base - 4:
                if random.random() < win_chance:
                    out.append(f'<rect x="{gx:.1f}" y="{gy:.1f}" width="4" height="5" '
                               f'fill="#f7d154" opacity="{random.uniform(0.35, 1.0):.2f}"/>')
                gy += 15
            gx += 13
        x += w + random.uniform(1, 6)
    return "".join(out)


def lamp_tree_tile(tw):
    """路边物件瓦片：一根灯柱 + 两棵行道树（近景层，速度快）。"""
    parts = []
    lx = tw * 0.28
    parts.append(f'<rect x="{lx:.0f}" y="150" width="4" height="132" fill="#161e30"/>'
                 f'<path d="M{lx:.0f} 150 q26 0 30 26" fill="none" stroke="#161e30" stroke-width="4"/>'
                 f'<circle cx="{lx+34:.0f}" cy="180" r="38" fill="url(#lampGlow)"/>'
                 f'<circle cx="{lx+34:.0f}" cy="180" r="5" fill="#ffefb8">'
                 f'<animate attributeName="opacity" values="1;0.82;1" dur="2.6s" repeatCount="indefinite"/></circle>')
    for i, tx in enumerate((tw * 0.66, tw * 0.95)):
        th = 44 + i * 8
        parts.append(f'<rect x="{tx:.0f}" y="{300-th}" width="5" height="{th+30}" fill="#101a2c"/>'
                     f'<circle cx="{tx+2:.0f}" cy="{300-th-10}" r="{20-i*4}" fill="#16233a"/>'
                     f'<circle cx="{tx+2:.0f}" cy="{300-th-10}" r="{20-i*4}" fill="#1b3054" opacity="0.5"/>')
    return "".join(parts)


def marking_tile(tw):
    """路面虚线瓦片：每块一个 dash，位移一个 tile 即严丝合缝。"""
    return (f'<rect x="14" y="462" width="{tw-72}" height="4" rx="2" fill="{LINE}" opacity="0.62"/>'
            f'<rect x="{tw*0.18:.0f}" y="360" width="46" height="2.6" rx="1.3" fill="{LINE}" opacity="0.2"/>')


def wheel(cx, cy, r):
    r2 = r - 7
    return f'''<g>
        <circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{TIRE}" stroke-width="11"/>
        <circle cx="{cx}" cy="{cy}" r="{r2}" fill="none" stroke="{FRAME}" stroke-width="2.4" opacity="0.85"/>
        <g stroke="#6d7891" stroke-width="1.5" opacity="0.8">
          <animateTransform attributeName="transform" type="rotate" from="0 {cx} {cy}" to="360 {cx} {cy}" dur="{WHEEL_DUR}s" repeatCount="indefinite"/>
          <line x1="{cx-r2+4}" y1="{cy}" x2="{cx+r2-4}" y2="{cy}"/>
          <line x1="{cx}" y1="{cy-r2+4}" x2="{cx}" y2="{cy+r2-4}"/>
          <line x1="{cx-r2*0.7:.1f}" y1="{cy-r2*0.7:.1f}" x2="{cx+r2*0.7:.1f}" y2="{cy+r2*0.7:.1f}"/>
          <line x1="{cx+r2*0.7:.1f}" y1="{cy-r2*0.7:.1f}" x2="{cx-r2*0.7:.1f}" y2="{cy+r2*0.7:.1f}"/>
        </g>
        <circle cx="{cx}" cy="{cy}" r="4.5" fill="{FRAME}"/>
      </g>'''


def scroll(tile_w, dur, inner, orient="x"):
    """把内层图案平铺两份并整体左移一个 tile 宽度 -> 无缝循环（标准视差手法）。

    关键约束：屏宽必须恰好是 tile_w 的整数倍，位移量必须严格等于 tile_w，
    否则循环处会出现跳变或黑边。
    """
    assert W % tile_w == 0, f"屏宽 {W} 不是 tile {tile_w} 的整数倍，滚动会露边"
    reps = W // tile_w
    body = []
    for i in range(reps + 1):          # 多铺一份，位移时右侧不留空
        body.append(f'<g transform="translate({i*tile_w} 0)">{inner}</g>')
    return f'''<g>
      <animateTransform attributeName="transform" type="translate"
        from="0 0" to="-{tile_w} 0" dur="{dur}s" repeatCount="indefinite"/>
      {"".join(body)}
    </g>'''


HEAD = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" font-family="Helvetica, Arial, sans-serif">
  <defs>
    <linearGradient id="sky" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="{SKY[0]}"/><stop offset="0.45" stop-color="{SKY[1]}"/>
      <stop offset="0.8" stop-color="{SKY[2]}"/><stop offset="1" stop-color="{SKY[3]}"/>
    </linearGradient>
    <radialGradient id="moonGlow"><stop offset="0" stop-color="#fdf6d4" stop-opacity="0.5"/>
      <stop offset="0.45" stop-color="#ccd6a8" stop-opacity="0.14"/><stop offset="1" stop-color="#ccd6a8" stop-opacity="0"/></radialGradient>
    <radialGradient id="lampGlow"><stop offset="0" stop-color="#ffe9a0" stop-opacity="0.75"/>
      <stop offset="1" stop-color="#ffe9a0" stop-opacity="0"/></radialGradient>
    <linearGradient id="road" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#1b2234"/><stop offset="1" stop-color="#0b0f18"/></linearGradient>
    <linearGradient id="beam" x1="0" y1="0" x2="1" y2="0">
      <stop offset="0" stop-color="{LIGHT}" stop-opacity="0.34"/><stop offset="1" stop-color="{LIGHT}" stop-opacity="0"/></linearGradient>
    <linearGradient id="pouchG" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="{POUCH_A}"/><stop offset="1" stop-color="{POUCH_B}"/></linearGradient>
    <linearGradient id="wingG" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#fdfaf0"/><stop offset="1" stop-color="#e6ddc8"/></linearGradient>
    <filter id="soft" x="-40%" y="-40%" width="180%" height="180%"><feGaussianBlur stdDeviation="7"/></filter>
  </defs>

  <rect width="{W}" height="{H}" fill="url(#sky)"/>
  <ellipse cx="330" cy="64" rx="320" ry="58" fill="#8fa6d8" opacity="0.055" transform="rotate(-12 330 64)" filter="url(#soft)"/>
  <g>
      {stars()}
  </g>
  <circle cx="524" cy="82" r="90" fill="url(#moonGlow)"/>
  <circle cx="524" cy="82" r="36" fill="{MOON}"/>
  <circle cx="539" cy="73" r="30" fill="{SKY[1]}" opacity="0.96"/>
  <circle cx="524" cy="82" r="36" fill="{MOON}" opacity="0.12"/>
  <g stroke="#1d2a45" stroke-width="2.2" fill="none" opacity="0.75" stroke-linecap="round">
    <path d="M112 122 q6 -6 12 0 q6 -6 12 0"/>
    <path d="M152 144 q5 -5 10 0 q5 -5 10 0"/>
  </g>

  <!-- 视差层 1：远景城市（最慢，11s 走完 640px） -->
  {scroll(640, 11.0, city_tile(640, 262, 26, 66, CITY_FAR, 0.10, 10))}

  <!-- 视差层 2：中景楼群（5s） -->
  {scroll(640, 5.0, city_tile(640, 276, 44, 112, CITY, 0.20, 9))}

  <!-- 路面 -->
  <rect x="0" y="282" width="{W}" height="{H-282}" fill="url(#road)"/>
  <rect x="0" y="280" width="{W}" height="3" fill="#333c52"/>
  <ellipse cx="486" cy="432" rx="150" ry="24" fill="{LIGHT}" opacity="0.1"/>

  <!-- 视差层 3：路面虚线（与地面同速 320px/s） -->
  {scroll(160, 0.5, marking_tile(160))}

  <!-- 视差层 4：路边灯柱与行道树（近景，同地面速） -->
  {scroll(320, 1.0, lamp_tree_tile(320))}
'''

RIDER = f'''
  <!-- 车灯光锥 -->
  <path d="M462 326 L640 292 L640 420 L462 348 Z" fill="url(#beam)">
    <animate attributeName="opacity" values="1;0.86;1" dur="2.4s" repeatCount="indefinite"/>
  </path>

  {wheel(*RA, WR)}
  {wheel(*FA, WR)}

  <g stroke="#5c6678" stroke-width="2.2" fill="none" opacity="0.9">
    <path d="M{RA[0]} {RA[1]} L{BB[0]} {BB[1]-15}"/><path d="M{RA[0]} {RA[1]} L{BB[0]} {BB[1]+15}"/>
  </g>
  <circle cx="{BB[0]}" cy="{BB[1]}" r="12" fill="none" stroke="{FRAME}" stroke-width="3"/>
  <circle cx="{BB[0]}" cy="{BB[1]}" r="4.5" fill="{FRAME}"/>

  {leg((300, 288), 2, BODY_SH, "#c3b79c", 9)}

  <g stroke="{FRAME}" stroke-width="7" fill="none" stroke-linecap="round" stroke-linejoin="round">
    <line x1="{SEAT[0]}" y1="{SEAT[1]}" x2="{BB[0]}" y2="{BB[1]}"/>
    <line x1="{SEAT[0]}" y1="{SEAT[1]}" x2="{HT[0]}" y2="{HT[1]}"/>
    <line x1="{BB[0]}" y1="{BB[1]}" x2="{HB[0]}" y2="{HB[1]}"/>
    <line x1="{SEAT[0]}" y1="{SEAT[1]}" x2="{RA[0]}" y2="{RA[1]}"/>
    <line x1="{BB[0]}" y1="{BB[1]}" x2="{RA[0]}" y2="{RA[1]}"/>
  </g>
  <line x1="{HB[0]}" y1="{HB[1]}" x2="{FA[0]}" y2="{FA[1]}" stroke="{FRAME}" stroke-width="6" stroke-linecap="round"/>
  <g stroke="{FRAME}" stroke-width="6" fill="none" stroke-linecap="round">
    <line x1="{HT[0]}" y1="{HT[1]}" x2="{HT[0]+8}" y2="{HT[1]-20}"/>
    <path d="M{HT[0]+8} {HT[1]-20} q18 -6 24 8"/>
  </g>
  <circle cx="{HT[0]+34}" cy="{HT[1]-11}" r="6" fill="#2c3547" stroke="{FRAME}" stroke-width="2"/>
  <rect x="{HT[0]+2}" y="{HT[1]-2}" width="15" height="11" rx="4" fill="#3a4459" stroke="{FRAME}" stroke-width="1.5"/>
  <circle cx="{HT[0]+17}" cy="{HT[1]+3}" r="4" fill="#fff6c9"/>
  <circle cx="{RA[0]-4}" cy="{RA[1]-20}" r="3.5" fill="#e2564c" opacity="0.95">
    <animate attributeName="opacity" values="0.95;0.35;0.95" dur="1.1s" repeatCount="indefinite"/>
  </circle>
  <path d="M{SEAT[0]-26} {SEAT[1]-4} q12 -13 32 -8 l6 7 q-20 5 -38 -1 z" fill="#d9dfe8"/>

  <!-- ===== 鹈鹕（整体随路面轻微起伏，模拟踩踏发力） ===== -->
  <g>
    <animateTransform attributeName="transform" type="translate"
      values="0 0;0 -2.4;0 0;0 1.4;0 0" dur="{CRANK_DUR}s" repeatCount="indefinite"/>

    <path d="M274 256 q-38 -12 -52 2 q24 12 48 18 z" fill="{BODY_SH}"/>
    <path d="M274 264 q-32 -2 -44 10 q22 8 44 10 z" fill="{BODY}" opacity="0.9"/>

    <ellipse cx="318" cy="262" rx="58" ry="42" fill="{BODY}" transform="rotate(-8 318 262)"/>
    <path d="M272 284 q48 26 100 0 q-14 32 -52 32 q-34 0 -48 -32 z" fill="{BODY_SH}" opacity="0.5"/>

    <path d="M344 240 q26 -26 18 -52 q-8 -24 -28 -30" fill="none" stroke="{BODY}" stroke-width="30" stroke-linecap="round"/>

    <path d="M336 196 q22 -6 36 4 q-6 12 -18 10 q4 10 -4 16 q-14 -8 -26 -10 z" fill="{SCARF}"/>
    <path d="M342 214 q-40 -4 -72 14 q22 4 44 2 q-26 12 -16 26 q26 -16 54 -20 z" fill="{SCARF}">
      <animate attributeName="d" dur="{CRANK_DUR}s" repeatCount="indefinite"
        values="M342 214 q-40 -4 -72 14 q22 4 44 2 q-26 12 -16 26 q26 -16 54 -20 z;
                M342 214 q-40 4 -72 22 q22 4 44 2 q-26 14 -16 28 q26 -18 54 -24 z;
                M342 214 q-40 -4 -72 14 q22 4 44 2 q-26 12 -16 26 q26 -16 54 -20 z"/>
    </path>
    <path d="M336 196 q22 -6 36 4" fill="none" stroke="#9c3b36" stroke-width="2" opacity="0.6"/>

    <circle cx="332" cy="160" r="26" fill="{BODY}"/>
    <path d="M318 137 q-8 -16 2 -23 q5 9 12 14 z" fill="{BODY_SH}"/>

    <path d="M352 149 q44 4 76 20 q9 5 0 8 q-44 -5 -78 -3 z" fill="{BEAK}"/>
    <path d="M352 149 q44 4 76 20" fill="none" stroke="#f3b96e" stroke-width="2" opacity="0.6"/>
    <g>
      <animateTransform attributeName="transform" type="rotate"
        values="0 353 168;-2.5 353 168;0 353 168" dur="{CRANK_DUR}s" repeatCount="indefinite"/>
      <path d="M353 168 q38 -3 76 3 q-2 25 -34 30 q-28 3 -42 -17 z" fill="url(#pouchG)"/>
      <path d="M353 168 q38 -3 76 3" fill="none" stroke="#c9741f" stroke-width="2" opacity="0.85"/>
      <path d="M429 171 q13 7 5 13 q-8 1 -9 -5 z" fill="#cf7a1e"/>
    </g>

    <circle cx="344" cy="152" r="5.6" fill="#1d2739"/>
    <circle cx="345.6" cy="150.3" r="1.9" fill="#fff"/>
    <ellipse cx="344" cy="152" rx="5.6" ry="5.6" fill="{BODY}" opacity="0">
      <animate attributeName="opacity" values="0;0;0.96;0;0" keyTimes="0;0.9;0.94;0.97;1" dur="4.8s" repeatCount="indefinite"/>
    </ellipse>

    <path d="M308 148 q0 -32 26 -34 q26 -2 30 26 q-28 -10 -56 8 z" fill="{HELMET}"/>
    <path d="M308 148 q28 -18 56 -8 l2 5 q-29 -7 -56 9 z" fill="#3b87ae"/>
    <path d="M310 148 q-9 2 -7 9 q11 -2 19 -7 z" fill="{HELMET}"/>
    <path d="M332 116 q15 11 21 28" stroke="#9fd2ec" stroke-width="2.4" fill="none" opacity="0.85"/>
  </g>

  {leg((308, 292), 0, BODY, "#c9bfa6", 10)}

  <g>
    <animateTransform attributeName="transform" type="rotate" from="0 {BB[0]} {BB[1]}" to="360 {BB[0]} {BB[1]}" dur="{CRANK_DUR}s" repeatCount="indefinite"/>
    <line x1="{BB[0]}" y1="{BB[1]}" x2="{PED[0][0]}" y2="{PED[0][1]}" stroke="{FRAME}" stroke-width="5" stroke-linecap="round"/>
    <line x1="{BB[0]}" y1="{BB[1]}" x2="{PED[2][0]}" y2="{PED[2][1]}" stroke="{FRAME}" stroke-width="5" stroke-linecap="round"/>
    <rect x="{PED[0][0]-9}" y="{PED[0][1]-3}" width="18" height="6" rx="3" fill="#d9dfe8"/>
    <rect x="{PED[2][0]-9}" y="{PED[2][1]-3}" width="18" height="6" rx="3" fill="#d9dfe8"/>
  </g>

  <path d="M300 246 q46 -22 96 6 q24 13 28 28 q-16 11 -34 3 q-46 -18 -90 -37 z" fill="url(#wingG)"/>
  <path d="M300 246 q46 -22 96 6 q24 13 28 28 q-16 11 -34 3 q-46 -18 -90 -37 z" fill="none" stroke="{BODY_SH}" stroke-width="2"/>
  <g stroke="{BODY_SH}" stroke-width="2" fill="none" opacity="0.95">
    <path d="M318 252 q16 6 30 16"/><path d="M332 246 q18 8 32 20"/><path d="M348 245 q18 10 30 22"/>
  </g>
  <g fill="#fdfaf0" stroke="{BODY_SH}" stroke-width="2.4" stroke-linejoin="round">
    <path d="M402 272 q17 8 23 21 q-12 7 -20 -3 z"/>
    <path d="M414 269 q17 9 22 22 q-12 6 -20 -4 z" opacity="0.92"/>
  </g>

  <g stroke="#9fb0cc" stroke-width="2.2" stroke-linecap="round" opacity="0.4">
    <line x1="150" y1="322" x2="196" y2="322"><animate attributeName="x1" values="120;150" dur="0.9s" repeatCount="indefinite"/><animate attributeName="opacity" values="0;0.45;0" dur="0.9s" repeatCount="indefinite"/></line>
    <line x1="158" y1="348" x2="214" y2="348"><animate attributeName="x1" values="110;158" dur="1.1s" repeatCount="indefinite"/><animate attributeName="opacity" values="0;0.38;0" dur="1.1s" repeatCount="indefinite"/></line>
    <line x1="148" y1="376" x2="190" y2="376"><animate attributeName="x1" values="112;148" dur="1.3s" repeatCount="indefinite"/><animate attributeName="opacity" values="0;0.32;0" dur="1.3s" repeatCount="indefinite"/></line>
  </g>

  <text x="24" y="34" font-size="13" fill="#7d8aa4" letter-spacing="4">NIGHT RIDE</text>
  <text x="24" y="52" font-size="9" fill="#5b677e" letter-spacing="2">pelican · bicycle · parallax</text>
</svg>
'''

svg = HEAD + RIDER
out = Path(__file__).with_suffix(".svg")
out.write_text(svg, encoding="utf-8")
print(f"written: {out} ({out.stat().st_size} bytes)")


