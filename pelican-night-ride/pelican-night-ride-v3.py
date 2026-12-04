# -*- coding: utf-8 -*-
"""「鹈鹕夜骑」矢量插画生成器 v3（纯标准库）。

修正 v2 的问题：鹈鹕腿被车架吞掉（与车架同色）、喙与围巾互相干扰、
身体过大压住车座。v3 统一了骨架坐标、腿加描边对比、喙/围巾分层。

用法: python pelican-night-ride-v3.py  ->  pelican-night-ride-v3.svg
"""
import random
from pathlib import Path

random.seed(20261203)
W, H = 640, 480

SKY = ["#070b1c", "#111d3e", "#1d3054", "#2a4468"]
CITY = "#0f1830"
CITY_FAR = "#15203a"
MOON = "#fbf2c4"
FRAME = "#b9c4d6"
FRAME_D = "#8592a8"
TIRE = "#2b3140"
BODY = "#f8f4e9"
BODY_SH = "#ded5be"
BEAK = "#e79f43"
POUCH_A = "#f8c47e"
POUCH_B = "#e09a3f"
HELMET = "#4fa3d1"
SCARF = "#c8504a"
LINE = "#c9cda8"
LIGHT = "#ffe9a0"

# ---------- 骨架坐标（单一真相源） ----------
RA = (238, 398)            # 后轮轴
FA = (466, 398)            # 前轮轴
WR = 50                    # 轮半径
BB = (362, 400)            # 中轴
SEAT = (310, 318)          # 座管顶
HT = (452, 306)            # 头管上端
HB = (448, 330)            # 头管下端
CRANK_R = 26
CRANK_DUR = 1.35

# 踏板一圈的四个位置（上→前→下→后）
PED = [
    (BB[0], BB[1] - CRANK_R),
    (BB[0] + CRANK_R, BB[1]),
    (BB[0], BB[1] + CRANK_R),
    (BB[0] - CRANK_R, BB[1]),
]


def leg_path(hip, phase_offset):
    """踏板循环中腿的两段式路径关键帧（hip→膝→脚）。"""
    pts = []
    for i in range(5):
        px, py = PED[(i + phase_offset) % 4]
        # 膝盖按踏板高度反相抬升
        knee = (hip[0] + 18 + (px - hip[0]) * 0.18, (hip[1] + py) / 2 - 16 + (py - BB[1]) * 0.25)
        pts.append(f"M{hip[0]} {hip[1]} L{knee[0]:.1f} {knee[1]:.1f} L{px} {py}")
    return ";".join(pts)


def stars(n=80):
    out = []
    for _ in range(n):
        x, y = random.uniform(0, W), random.uniform(0, 258)
        o = max(0.12, 1.0 - y / 320.0) * random.uniform(0.55, 1.0)
        r = random.choice([0.8, 1.0, 1.2, 1.6, 2.0]) * (0.65 + o * 0.55)
        d = round(random.uniform(2.2, 5.2), 2)
        out.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r:.1f}" fill="#fff" opacity="{o:.2f}">'
            f'<animate attributeName="opacity" values="{o:.2f};{o*0.22:.2f};{o:.2f}" dur="{d}s" repeatCount="indefinite"/></circle>'
        )
    return "\n      ".join(out)


def skyline():
    far, near, win = [], [], []
    x = -16
    while x < W + 16:
        w, h = random.uniform(26, 54), random.uniform(26, 66)
        far.append(f'<rect x="{x:.1f}" y="{262-h:.1f}" width="{w:.1f}" height="{h+12:.1f}" fill="{CITY_FAR}"/>')
        x += w + random.uniform(3, 12)
    x = -24
    while x < W + 16:
        w, h = random.uniform(32, 66), random.uniform(44, 112)
        top = 276 - h
        near.append(f'<rect x="{x:.1f}" y="{top:.1f}" width="{w:.1f}" height="{h+24:.1f}" fill="{CITY}"/>')
        gx = x + 9
        while gx < x + w - 9:
            gy = top + 14
            while gy < 272:
                if random.random() < 0.2:
                    win.append(f'<rect x="{gx:.1f}" y="{gy:.1f}" width="4" height="5" fill="#f7d154" opacity="{random.uniform(0.4,1.0):.2f}"/>')
                gy += 15
            gx += 13
        x += w + random.uniform(2, 8)
    return "\n      ".join(far + near + win)


def wheel(cx, cy, r):
    r2 = r - 7
    return f'''<g>
        <circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{TIRE}" stroke-width="11"/>
        <circle cx="{cx}" cy="{cy}" r="{r2}" fill="none" stroke="{FRAME}" stroke-width="2.4" opacity="0.85"/>
        <g stroke="#6d7891" stroke-width="1.5" opacity="0.8">
          <animateTransform attributeName="transform" type="rotate" from="0 {cx} {cy}" to="360 {cx} {cy}" dur="0.8s" repeatCount="indefinite"/>
          <line x1="{cx-r2+4}" y1="{cy}" x2="{cx+r2-4}" y2="{cy}"/>
          <line x1="{cx}" y1="{cy-r2+4}" x2="{cx}" y2="{cy+r2-4}"/>
          <line x1="{cx-r2*0.7:.1f}" y1="{cy-r2*0.7:.1f}" x2="{cx+r2*0.7:.1f}" y2="{cy+r2*0.7:.1f}"/>
          <line x1="{cx+r2*0.7:.1f}" y1="{cy-r2*0.7:.1f}" x2="{cx-r2*0.7:.1f}" y2="{cy+r2*0.7:.1f}"/>
        </g>
        <circle cx="{cx}" cy="{cy}" r="4.5" fill="{FRAME}"/>
      </g>'''


def leg(hip, offset, color, outline, w=9):
    d = leg_path(hip, offset)
    return f'''<g fill="none" stroke-linecap="round" stroke-linejoin="round">
        <path d="{d.split(';')[0]}" stroke="{outline}" stroke-width="{w+4}">
          <animate attributeName="d" dur="{CRANK_DUR}s" repeatCount="indefinite" values="{d}"/>
        </path>
        <path d="{d.split(';')[0]}" stroke="{color}" stroke-width="{w}">
          <animate attributeName="d" dur="{CRANK_DUR}s" repeatCount="indefinite" values="{d}"/>
        </path>
      </g>'''


svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" font-family="Helvetica, Arial, sans-serif">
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

  <!-- 夜空 -->
  <rect width="{W}" height="{H}" fill="url(#sky)"/>
  <ellipse cx="330" cy="64" rx="320" ry="58" fill="#8fa6d8" opacity="0.055" transform="rotate(-12 330 64)" filter="url(#soft)"/>
  <g>
      {stars()}
  </g>

  <!-- 月亮 -->
  <circle cx="524" cy="82" r="90" fill="url(#moonGlow)"/>
  <circle cx="524" cy="82" r="36" fill="{MOON}"/>
  <circle cx="539" cy="73" r="30" fill="{SKY[1]}" opacity="0.96"/>
  <circle cx="524" cy="82" r="36" fill="{MOON}" opacity="0.12"/>

  <!-- 候鸟 -->
  <g stroke="#1d2a45" stroke-width="2.2" fill="none" opacity="0.8" stroke-linecap="round">
    <path d="M112 122 q6 -6 12 0 q6 -6 12 0"/>
    <path d="M152 144 q5 -5 10 0 q5 -5 10 0"/>
    <path d="M86 152 q4 -4 8 0 q4 -4 8 0"/>
  </g>

  <!-- 城市 -->
  <g>
      {skyline()}
  </g>

  <!-- 路灯 -->
  <g>
    <rect x="592" y="146" width="4" height="140" fill="#161e30"/>
    <path d="M594 146 q28 0 32 28" fill="none" stroke="#161e30" stroke-width="4"/>
    <circle cx="628" cy="178" r="40" fill="url(#lampGlow)"/>
    <circle cx="628" cy="178" r="5" fill="#ffefb8"/>
  </g>

  <!-- 路面 -->
  <rect x="0" y="282" width="{W}" height="{H-282}" fill="url(#road)"/>
  <rect x="0" y="280" width="{W}" height="3" fill="#333c52"/>
  <ellipse cx="486" cy="432" rx="150" ry="24" fill="{LIGHT}" opacity="0.1"/>
  <g fill="{LINE}" opacity="0.6">
    <rect x="10" y="462" width="80" height="4" rx="2"/><rect x="126" y="462" width="80" height="4" rx="2"/>
    <rect x="242" y="462" width="80" height="4" rx="2"/><rect x="358" y="462" width="80" height="4" rx="2"/>
    <rect x="474" y="462" width="80" height="4" rx="2"/><rect x="590" y="462" width="60" height="4" rx="2"/>
  </g>
  <g fill="{LINE}" opacity="0.2">
    <rect x="52" y="360" width="50" height="2.6" rx="1.3"/><rect x="202" y="360" width="50" height="2.6" rx="1.3"/>
    <rect x="352" y="360" width="50" height="2.6" rx="1.3"/><rect x="502" y="360" width="50" height="2.6" rx="1.3"/>
  </g>

  <!-- 速度线 -->
  <g stroke="#9fb0cc" stroke-width="2.2" stroke-linecap="round" opacity="0.35">
    <line x1="150" y1="322" x2="196" y2="322"><animate attributeName="x1" values="120;150" dur="0.9s" repeatCount="indefinite"/><animate attributeName="opacity" values="0;0.4;0" dur="0.9s" repeatCount="indefinite"/></line>
    <line x1="158" y1="348" x2="214" y2="348"><animate attributeName="x1" values="110;158" dur="1.1s" repeatCount="indefinite"/><animate attributeName="opacity" values="0;0.35;0" dur="1.1s" repeatCount="indefinite"/></line>
    <line x1="148" y1="376" x2="190" y2="376"><animate attributeName="x1" values="112;148" dur="1.3s" repeatCount="indefinite"/><animate attributeName="opacity" values="0;0.3;0" dur="1.3s" repeatCount="indefinite"/></line>
  </g>

  <!-- 车灯光锥 -->
  <path d="M462 326 L640 292 L640 420 L462 348 Z" fill="url(#beam)"/>

  <!-- ===== 自行车 ===== -->
  {wheel(*RA, WR)}
  {wheel(*FA, WR)}

  <!-- 链条 -->
  <g stroke="#5c6678" stroke-width="2.2" fill="none" opacity="0.9">
    <path d="M{RA[0]} {RA[1]} L{BB[0]} {BB[1]-15}"/><path d="M{RA[0]} {RA[1]} L{BB[0]} {BB[1]+15}"/>
  </g>
  <circle cx="{BB[0]}" cy="{BB[1]}" r="12" fill="none" stroke="{FRAME}" stroke-width="3"/>
  <circle cx="{BB[0]}" cy="{BB[1]}" r="4.5" fill="{FRAME}"/>

  <!-- 远侧腿（在身体后方） -->
  {leg((300, 288), 2, BODY_SH, "#c3b79c", 9)}

  <!-- 车架 -->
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
  <!-- 车灯 -->
  <rect x="{HT[0]+2}" y="{HT[1]-2}" width="15" height="11" rx="4" fill="#3a4459" stroke="{FRAME}" stroke-width="1.5"/>
  <circle cx="{HT[0]+17}" cy="{HT[1]+3}" r="4" fill="#fff6c9"/>
  <circle cx="{RA[0]-4}" cy="{RA[1]-20}" r="3.5" fill="#e2564c" opacity="0.95"/>
  <!-- 车座 -->
  <path d="M{SEAT[0]-26} {SEAT[1]-4} q12 -13 32 -8 l6 7 q-20 5 -38 -1 z" fill="#d9dfe8"/>

  <!-- ===== 鹈鹕 ===== -->
  <!-- 尾羽 -->
  <path d="M{274} {256} q-38 -12 -52 2 q24 12 48 18 z" fill="{BODY_SH}"/>
  <path d="M274 264 q-32 -2 -44 10 q22 8 44 10 z" fill="{BODY}" opacity="0.9"/>

  <!-- 身体 -->
  <ellipse cx="318" cy="262" rx="58" ry="42" fill="{BODY}" transform="rotate(-8 318 262)"/>
  <path d="M272 284 q48 26 100 0 q-14 32 -52 32 q-34 0 -48 -32 z" fill="{BODY_SH}" opacity="0.5"/>

  <!-- 脖子 -->
  <path d="M344 240 q26 -26 18 -52 q-8 -24 -28 -30" fill="none" stroke="{BODY}" stroke-width="30" stroke-linecap="round"/>

  <!-- 围巾（绕颈、向后飘） -->
  <path d="M336 196 q22 -6 36 4 q-6 12 -18 10 q4 10 -4 16 q-14 -8 -26 -10 z" fill="{SCARF}"/>
  <path d="M342 214 q-40 -4 -72 14 q22 4 44 2 q-26 12 -16 26 q26 -16 54 -20 z" fill="{SCARF}">
    <animate attributeName="d" dur="{CRANK_DUR}s" repeatCount="indefinite"
      values="M342 214 q-40 -4 -72 14 q22 4 44 2 q-26 12 -16 26 q26 -16 54 -20 z;
              M342 214 q-40 4 -72 22 q22 4 44 2 q-26 14 -16 28 q26 -18 54 -24 z;
              M342 214 q-40 -4 -72 14 q22 4 44 2 q-26 12 -16 26 q26 -16 54 -20 z"/>
  </path>
  <path d="M336 196 q22 -6 36 4" fill="none" stroke="#9c3b36" stroke-width="2" opacity="0.6"/>

  <!-- 头 -->
  <circle cx="332" cy="160" r="26" fill="{BODY}"/>
  <!-- 羽冠 -->
  <path d="M318 137 q-8 -16 2 -23 q5 9 12 14 z" fill="{BODY_SH}"/>

  <!-- 喙：上颌 -->
  <path d="M352 149 q44 4 76 20 q9 5 0 8 q-44 -5 -78 -3 z" fill="{BEAK}"/>
  <path d="M352 149 q44 4 76 20" fill="none" stroke="#f3b96e" stroke-width="2" opacity="0.6"/>
  <!-- 喙：喉囊 -->
  <path d="M353 168 q38 -3 76 3 q-2 25 -34 30 q-28 3 -42 -17 z" fill="url(#pouchG)"/>
  <path d="M353 168 q38 -3 76 3" fill="none" stroke="#c9741f" stroke-width="2" opacity="0.85"/>
  <path d="M429 171 q13 7 5 13 q-8 1 -9 -5 z" fill="#cf7a1e"/>

  <!-- 眼睛 -->
  <circle cx="344" cy="152" r="5.6" fill="#1d2739"/>
  <circle cx="345.6" cy="150.3" r="1.9" fill="#fff"/>
  <ellipse cx="344" cy="152" rx="5.6" ry="5.6" fill="{BODY}" opacity="0">
    <animate attributeName="opacity" values="0;0;0.96;0;0" keyTimes="0;0.9;0.94;0.97;1" dur="4.8s" repeatCount="indefinite"/>
  </ellipse>

  <!-- 头盔 -->
  <path d="M308 148 q0 -32 26 -34 q26 -2 30 26 q-28 -10 -56 8 z" fill="{HELMET}"/>
  <path d="M308 148 q28 -18 56 -8 l2 5 q-29 -7 -56 9 z" fill="#3b87ae"/>
  <path d="M310 148 q-9 2 -7 9 q11 -2 19 -7 z" fill="{HELMET}"/>
  <path d="M332 116 q15 11 21 28" stroke="#9fd2ec" stroke-width="2.4" fill="none" opacity="0.85"/>

  <!-- 近侧腿（在身体前方） -->
  {leg((308, 292), 0, BODY, "#c9bfa6", 10)}

  <!-- 曲柄 -->
  <g>
    <animateTransform attributeName="transform" type="rotate" from="0 {BB[0]} {BB[1]}" to="360 {BB[0]} {BB[1]}" dur="{CRANK_DUR}s" repeatCount="indefinite"/>
    <line x1="{BB[0]}" y1="{BB[1]}" x2="{PED[0][0]}" y2="{PED[0][1]}" stroke="{FRAME}" stroke-width="5" stroke-linecap="round"/>
    <line x1="{BB[0]}" y1="{BB[1]}" x2="{PED[2][0]}" y2="{PED[2][1]}" stroke="{FRAME}" stroke-width="5" stroke-linecap="round"/>
    <rect x="{PED[0][0]-9}" y="{PED[0][1]-3}" width="18" height="6" rx="3" fill="#d9dfe8"/>
    <rect x="{PED[2][0]-9}" y="{PED[2][1]-3}" width="18" height="6" rx="3" fill="#d9dfe8"/>
  </g>

  <!-- 翅膀：握住车把 -->
  <path d="M300 246 q46 -22 96 6 q24 13 28 28 q-16 11 -34 3 q-46 -18 -90 -37 z" fill="url(#wingG)"/>
  <path d="M300 246 q46 -22 96 6 q24 13 28 28 q-16 11 -34 3 q-46 -18 -90 -37 z" fill="none" stroke="{BODY_SH}" stroke-width="2"/>
  <g stroke="{BODY_SH}" stroke-width="2" fill="none" opacity="0.95">
    <path d="M318 252 q16 6 30 16"/><path d="M332 246 q18 8 32 20"/><path d="M348 245 q18 10 30 22"/>
  </g>
  <!-- 翼尖羽毛扣在车把上 -->
  <g fill="#fdfaf0" stroke="{BODY_SH}" stroke-width="2.4" stroke-linejoin="round">
    <path d="M402 272 q17 8 23 21 q-12 7 -20 -3 z"/>
    <path d="M414 269 q17 9 22 22 q-12 6 -20 -4 z" opacity="0.92"/>
  </g>

  <!-- 光点 -->
  <g fill="{LIGHT}">
    <circle cx="96" cy="336" r="2.2" opacity="0.85"><animate attributeName="opacity" values="0.85;0.15;0.85" dur="3.2s" repeatCount="indefinite"/></circle>
    <circle cx="152" cy="384" r="1.8" opacity="0.7"><animate attributeName="opacity" values="0.7;0.1;0.7" dur="4.1s" repeatCount="indefinite"/></circle>
    <circle cx="566" cy="366" r="2.0" opacity="0.8"><animate attributeName="opacity" values="0.8;0.1;0.8" dur="2.7s" repeatCount="indefinite"/></circle>
    <circle cx="612" cy="428" r="1.6" opacity="0.6"><animate attributeName="opacity" values="0.6;0.1;0.6" dur="3.9s" repeatCount="indefinite"/></circle>
  </g>

  <!-- 标题 -->
  <text x="24" y="34" font-size="13" fill="#7d8aa4" letter-spacing="4">NIGHT RIDE</text>
  <text x="24" y="52" font-size="9" fill="#5b677e" letter-spacing="2">pelican · bicycle · vector</text>
</svg>
'''

out = Path(__file__).with_suffix(".svg")
out.write_text(svg, encoding="utf-8")
print(f"written: {out} ({out.stat().st_size} bytes)")