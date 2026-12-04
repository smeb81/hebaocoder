# -*- coding: utf-8 -*-
"""生成「鹈鹕夜骑」矢量插画 SVG（纯标准库，零依赖）。

用法: python pelican-night-ride-v2.py  ->  输出 pelican-night-ride-v2.svg
"""
import random
from pathlib import Path

W, H = 640, 480
random.seed(20261203)

# ---------- 调色板 ----------
SKY = ["#070b1c", "#122043", "#1e3259", "#2c4670"]
MOON = "#fbf2c4"
CITY = "#111a31"
CITY_FAR = "#16203a"
ROAD_TOP = "#1a2032"
ROAD_BOT = "#0d111b"
LINE = "#c9cda8"
FRAME = "#b7c2d4"
TIRE = "#2b3140"
BODY = "#f7f3e7"
BODY_SH = "#e3dcc9"
BEAK = "#e8892b"
POUCH = "#f2ae57"
HELMET = "#4fa3d1"
SCARF = "#c8504a"
LIGHT = "#ffe9a0"


def stars(n=70):
    out = []
    for _ in range(n):
        x = random.uniform(0, W)
        y = random.uniform(0, 250)
        # 越靠上越亮
        o = max(0.15, 1.0 - y / 300.0) * random.uniform(0.5, 1.0)
        r = random.choice([0.8, 1.0, 1.2, 1.6, 2.0]) * (0.6 + o * 0.6)
        dur = round(random.uniform(2.2, 5.0), 2)
        out.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r:.1f}" fill="#ffffff" opacity="{o:.2f}">'
            f'<animate attributeName="opacity" values="{o:.2f};{o*0.25:.2f};{o:.2f}" '
            f'dur="{dur}s" repeatCount="indefinite"/></circle>'
        )
    return "\n    ".join(out)


def skyline():
    """两层城市剪影 + 零星亮窗"""
    out = []
    # 远景层
    x = -10
    while x < W + 10:
        w = random.uniform(24, 52)
        h = random.uniform(28, 70)
        out.append(f'<rect x="{x:.1f}" y="{252 - h:.1f}" width="{w:.1f}" height="{h + 10:.1f}" fill="{CITY_FAR}"/>')
        x += w + random.uniform(4, 14)
    # 近景层
    x = -20
    windows = []
    while x < W + 10:
        w = random.uniform(30, 64)
        h = random.uniform(40, 108)
        top = 268 - h
        out.append(f'<rect x="{x:.1f}" y="{top:.1f}" width="{w:.1f}" height="{h + 20:.1f}" fill="{CITY}"/>')
        # 窗户网格
        gx = x + 8
        while gx < x + w - 8:
            gy = top + 12
            while gy < 265:
                if random.random() < 0.22:
                    windows.append(
                        f'<rect x="{gx:.1f}" y="{gy:.1f}" width="4" height="5" fill="#f7d154" opacity="{random.uniform(0.45,1.0):.2f}"/>'
                    )
                gy += 14
            gx += 12
        x += w + random.uniform(2, 9)
    return "\n    ".join(out + windows)


def wheel(cx, cy, r):
    return f"""
    <g>
      <circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{TIRE}" stroke-width="11"/>
      <circle cx="{cx}" cy="{cy}" r="{r - 6}" fill="none" stroke="{FRAME}" stroke-width="2.5" opacity="0.9"/>
      <g stroke="#6a7590" stroke-width="1.6" opacity="0.85">
        <animateTransform attributeName="transform" type="rotate" from="0 {cx} {cy}" to="360 {cx} {cy}" dur="0.8s" repeatCount="indefinite"/>
        <line x1="{cx - r + 8}" y1="{cy}" x2="{cx + r - 8}" y2="{cy}"/>
        <line x1="{cx}" y1="{cy - r + 8}" x2="{cx}" y2="{cy + r - 8}"/>
        <line x1="{cx - r * 0.72:.1f}" y1="{cy - r * 0.72:.1f}" x2="{cx + r * 0.72:.1f}" y2="{cy + r * 0.72:.1f}"/>
        <line x1="{cx + r * 0.72:.1f}" y1="{cy - r * 0.72:.1f}" x2="{cx - r * 0.72:.1f}" y2="{cy + r * 0.72:.1f}"/>
      </g>
      <circle cx="{cx}" cy="{cy}" r="5" fill="{FRAME}"/>
    </g>"""


# ---------- 自行车几何 ----------
RA = (252, 400)   # 后轴
FA = (452, 400)   # 前轴
BB = (352, 402)   # 中轴
SEAT = (302, 330)  # 座管顶
HEAD_T = (440, 318)  # 头管上端
HEAD_B = (436, 336)  # 头管下端

svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" font-family="Helvetica, Arial, sans-serif">
  <defs>
    <linearGradient id="sky" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="{SKY[0]}"/>
      <stop offset="0.45" stop-color="{SKY[1]}"/>
      <stop offset="0.78" stop-color="{SKY[2]}"/>
      <stop offset="1" stop-color="{SKY[3]}"/>
    </linearGradient>
    <radialGradient id="moonGlow" cx="0.5" cy="0.5" r="0.5">
      <stop offset="0" stop-color="#fdf6d4" stop-opacity="0.55"/>
      <stop offset="0.45" stop-color="#d8dcb0" stop-opacity="0.16"/>
      <stop offset="1" stop-color="#d8dcb0" stop-opacity="0"/>
    </radialGradient>
    <linearGradient id="road" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="{ROAD_TOP}"/>
      <stop offset="1" stop-color="{ROAD_BOT}"/>
    </linearGradient>
    <radialGradient id="lampGlow" cx="0.5" cy="0.5" r="0.5">
      <stop offset="0" stop-color="#ffe9a0" stop-opacity="0.7"/>
      <stop offset="1" stop-color="#ffe9a0" stop-opacity="0"/>
    </radialGradient>
    <linearGradient id="beam" x1="0" y1="0" x2="1" y2="0">
      <stop offset="0" stop-color="{LIGHT}" stop-opacity="0.30"/>
      <stop offset="1" stop-color="{LIGHT}" stop-opacity="0"/>
    </linearGradient>
    <linearGradient id="pouchG" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#f7c274"/>
      <stop offset="1" stop-color="#e59a42"/>
    </linearGradient>
    <filter id="soft" x="-40%" y="-40%" width="180%" height="180%">
      <feGaussianBlur stdDeviation="6"/>
    </filter>
  </defs>

  <!-- ===== 夜空 ===== -->
  <rect width="{W}" height="{H}" fill="url(#sky)"/>

  <!-- 银河薄雾 -->
  <ellipse cx="330" cy="70" rx="300" ry="60" fill="#8fa6d8" opacity="0.05" transform="rotate(-12 330 70)" filter="url(#soft)"/>

  <!-- 星星 -->
  <g>
    {stars()}
  </g>

  <!-- 月亮 -->
  <circle cx="520" cy="86" r="86" fill="url(#moonGlow)"/>
  <circle cx="520" cy="86" r="34" fill="{MOON}"/>
  <circle cx="534" cy="78" r="28" fill="{SKY[1]}" opacity="0.95"/>
  <circle cx="520" cy="86" r="34" fill="{MOON}" opacity="0.14"/>

  <!-- 飞行中的候鸟 -->
  <g stroke="#22304f" stroke-width="2.2" fill="none" opacity="0.75" stroke-linecap="round">
    <path d="M120 128 q6 -6 12 0 q6 -6 12 0"/>
    <path d="M158 150 q5 -5 10 0 q5 -5 10 0"/>
    <path d="M96 158 q4 -4 8 0 q4 -4 8 0"/>
  </g>

  <!-- ===== 城市天际线 ===== -->
  <g>
    {skyline()}
  </g>

  <!-- 路灯 -->
  <g>
    <rect x="586" y="150" width="4" height="130" fill="#1b2438"/>
    <path d="M588 150 q26 0 30 26" fill="none" stroke="#1b2438" stroke-width="4"/>
    <circle cx="620" cy="180" r="34" fill="url(#lampGlow)"/>
    <circle cx="620" cy="180" r="5" fill="#ffefb8"/>
  </g>

  <!-- ===== 路面 ===== -->
  <rect x="0" y="276" width="{W}" height="{H-276}" fill="url(#road)"/>
  <rect x="0" y="274" width="{W}" height="3" fill="#39415a"/>
  <!-- 路面反光 -->
  <ellipse cx="470" cy="430" rx="140" ry="26" fill="#ffe9a0" opacity="0.10"/>
  <!-- 车道虚线（带透视） -->
  <g fill="{LINE}" opacity="0.65">
    <rect x="6" y="452" width="74" height="4" rx="2"/>
    <rect x="112" y="452" width="74" height="4" rx="2"/>
    <rect x="218" y="452" width="74" height="4" rx="2"/>
    <rect x="324" y="452" width="74" height="4" rx="2"/>
    <rect x="430" y="452" width="74" height="4" rx="2"/>
    <rect x="536" y="452" width="74" height="4" rx="2"/>
  </g>
  <g fill="{LINE}" opacity="0.22">
    <rect x="60" y="352" width="46" height="2.5" rx="1.2"/>
    <rect x="200" y="352" width="46" height="2.5" rx="1.2"/>
    <rect x="340" y="352" width="46" height="2.5" rx="1.2"/>
    <rect x="480" y="352" width="46" height="2.5" rx="1.2"/>
  </g>

  <!-- ===== 车灯光锥 ===== -->
  <path d="M447 330 L640 300 L640 412 L447 348 Z" fill="url(#beam)"/>

  <!-- ===== 自行车 ===== -->
  {wheel(*RA, 48)}
  {wheel(*FA, 48)}

  <!-- 链条 -->
  <g stroke="#5c6678" stroke-width="2.2" fill="none" opacity="0.9">
    <path d="M252 400 L352 386 M252 400 L352 418"/>
  </g>
  <circle cx="352" cy="402" r="13" fill="none" stroke="{FRAME}" stroke-width="3"/>
  <circle cx="352" cy="402" r="5" fill="{FRAME}"/>

  <!-- 车架 -->
  <g stroke="{FRAME}" stroke-width="7" fill="none" stroke-linecap="round" stroke-linejoin="round">
    <line x1="{SEAT[0]}" y1="{SEAT[1]}" x2="{BB[0]}" y2="{BB[1]}"/>
    <line x1="{SEAT[0]}" y1="{SEAT[1]}" x2="{HEAD_T[0]}" y2="{HEAD_T[1]}"/>
    <line x1="{BB[0]}" y1="{BB[1]}" x2="{HEAD_B[0]}" y2="{HEAD_B[1]}"/>
    <line x1="{SEAT[0]}" y1="{SEAT[1]}" x2="{RA[0]}" y2="{RA[1]}"/>
    <line x1="{BB[0]}" y1="{BB[1]}" x2="{RA[0]}" y2="{RA[1]}"/>
  </g>
  <!-- 前叉 -->
  <line x1="{HEAD_B[0]}" y1="{HEAD_B[1]}" x2="{FA[0]}" y2="{FA[1]}" stroke="{FRAME}" stroke-width="6" stroke-linecap="round"/>
  <!-- 车把 -->
  <g stroke="{FRAME}" stroke-width="6" fill="none" stroke-linecap="round">
    <line x1="{HEAD_T[0]}" y1="{HEAD_T[1]}" x2="448" y2="298"/>
    <path d="M448 298 q16 -4 20 8"/>
  </g>
  <circle cx="469" cy="308" r="6" fill="#2c3547" stroke="{FRAME}" stroke-width="2"/>
  <!-- 车灯 -->
  <rect x="450" y="322" width="14" height="11" rx="4" fill="#3a4459" stroke="{FRAME}" stroke-width="1.5"/>
  <circle cx="464" cy="327" r="4" fill="#fff6c9"/>
  <!-- 车座 -->
  <path d="M282 328 q10 -12 30 -8 l6 6 q-18 4 -36 -1 z" fill="#d9dfe8"/>
  <!-- 尾灯 -->
  <circle cx="248" cy="382" r="3.5" fill="#e2564c" opacity="0.95"/>

  <!-- ===== 鹈鹕 ===== -->
  <!-- 尾羽 -->
  <path d="M258 300 q-34 -10 -46 2 q22 10 44 16 z" fill="{BODY_SH}"/>
  <path d="M258 306 q-30 -2 -40 8 q20 8 40 10 z" fill="{BODY}" opacity="0.8"/>

  <!-- 身体（略前倾） -->
  <ellipse cx="308" cy="288" rx="60" ry="42" fill="{BODY}" transform="rotate(-8 308 288)"/>
  <!-- 腹部阴影 -->
  <path d="M262 306 q46 26 96 2 q-14 30 -50 30 q-32 0 -46 -32 z" fill="{BODY_SH}" opacity="0.55"/>

  <!-- 后腿（远侧，颜色更深） -->
  <g stroke="{BODY_SH}" stroke-width="7" stroke-linecap="round" fill="none">
    <path d="M300 318 L352 402">
      <animate attributeName="d" dur="1.4s" repeatCount="indefinite"
        values="M300 318 L352 402; M300 318 L344 380; M300 318 L352 376; M300 318 L360 380; M300 318 L352 402"/>
    </path>
    <path d="M352 402 l-9 6" stroke-width="6"/>
  </g>

  <!-- 前腿（近侧） -->
  <g stroke="{BODY}" stroke-width="7.5" stroke-linecap="round" fill="none">
    <path d="M316 320 L352 402">
      <animate attributeName="d" dur="1.4s" repeatCount="indefinite"
        values="M316 320 L352 376; M316 320 L360 380; M316 320 L352 402; M316 320 L344 380; M316 320 L352 376"/>
    </path>
    <path d="M352 402 l-9 6" stroke-width="6.5"/>
  </g>

  <!-- 曲柄（随踏频旋转） -->
  <g>
    <animateTransform attributeName="transform" type="rotate" from="0 352 402" to="360 352 402" dur="1.4s" repeatCount="indefinite"/>
    <line x1="352" y1="402" x2="352" y2="376" stroke="{FRAME}" stroke-width="5" stroke-linecap="round"/>
    <line x1="352" y1="402" x2="352" y2="428" stroke="{FRAME}" stroke-width="5" stroke-linecap="round"/>
    <rect x="343" y="424" width="18" height="6" rx="3" fill="#d9dfe8"/>
    <rect x="343" y="372" width="18" height="6" rx="3" fill="#d9dfe8"/>
  </g>

  <!-- 脖子（S 形，粗描边） -->
  <path d="M336 268 q30 -38 18 -70 q-10 -26 -34 -30" fill="none" stroke="{BODY}" stroke-width="30" stroke-linecap="round"/>
  <path d="M336 268 q30 -38 18 -70 q-10 -26 -34 -30" fill="none" stroke="{BODY_SH}" stroke-width="30" stroke-linecap="round" opacity="0.35" transform="translate(3,3)"/>

  <!-- 头部 -->
  <circle cx="318" cy="166" r="23" fill="{BODY}"/>
  <!-- 头顶小羽冠 -->
  <path d="M306 146 q-6 -14 2 -20 q4 8 10 12 z" fill="{BODY_SH}"/>

  <!-- 喙：上颌 -->
  <path d="M336 158 q56 4 84 22 q10 6 2 8 q-46 -4 -86 -2 z" fill="{BEAK}"/>
  <!-- 喙：喉囊 -->
  <path d="M338 182 q40 -2 82 4 q-6 26 -40 30 q-30 3 -44 -18 z" fill="url(#pouchG)"/>
  <path d="M338 182 q40 -2 82 4" fill="none" stroke="#c9741f" stroke-width="2" opacity="0.8"/>
  <!-- 喙尖 -->
  <path d="M418 176 q14 6 6 12 q-8 2 -10 -4 z" fill="#d2761d"/>

  <!-- 眼睛 + 眨眼 -->
  <g>
    <circle cx="330" cy="158" r="5.5" fill="#1d2739"/>
    <circle cx="331.6" cy="156.4" r="1.8" fill="#ffffff"/>
    <circle cx="330" cy="158" r="5.5" fill="#f2c9a0" opacity="0">
      <animate attributeName="opacity" values="0;0;0.95;0" keyTimes="0;0.92;0.96;1" dur="4.6s" repeatCount="indefinite"/>
    </circle>
  </g>

  <!-- 头盔 -->
  <path d="M295 152 q2 -30 26 -32 q24 -2 28 24 q-27 -8 -54 8 z" fill="{HELMET}"/>
  <path d="M295 152 q27 -16 54 -8 l2 5 q-28 -6 -54 8 z" fill="#3b87ae"/>
  <path d="M297 152 q-8 2 -6 8 q10 -2 18 -6 z" fill="{HELMET}"/>
  <path d="M318 122 q14 10 20 26" stroke="#8ec9e8" stroke-width="2.5" fill="none" opacity="0.85"/>

  <!-- 翅膀：伸向车把 -->
  <path d="M300 268 q40 -30 96 -2 q22 12 30 30 q-16 12 -34 4 q-46 -18 -92 -32 z" fill="{BODY}"/>
  <path d="M300 268 q40 -30 96 -2 q22 12 30 30 q-16 12 -34 4 q-46 -18 -92 -32 z" fill="none" stroke="{BODY_SH}" stroke-width="2"/>
  <!-- 翼尖羽毛握把 -->
  <g stroke="{BODY_SH}" stroke-width="2.6" fill="{BODY}" stroke-linejoin="round">
    <path d="M392 288 q18 10 22 26 q-12 6 -20 -4 z"/>
    <path d="M404 292 q18 10 22 26 q-12 6 -20 -4 z" opacity="0.85"/>
  </g>
  <!-- 羽毛纹理 -->
  <g stroke="{BODY_SH}" stroke-width="2" fill="none" opacity="0.9">
    <path d="M318 272 q16 6 30 16"/>
    <path d="M330 266 q18 8 32 20"/>
    <path d="M344 264 q18 10 30 22"/>
  </g>

  <!-- 围巾（向后飘） -->
  <path fill="{SCARF}" d="M348 186 q44 -6 70 12 q-16 6 -34 2 q22 12 12 24 q-26 -14 -50 -18 z">
    <animate attributeName="d" dur="1.4s" repeatCount="indefinite"
      values="M348 186 q44 -6 70 12 q-16 6 -34 2 q22 12 12 24 q-26 -14 -50 -18 z;
              M348 186 q44 2 70 20 q-16 6 -34 2 q22 14 12 26 q-26 -14 -50 -20 z;
              M348 186 q44 -6 70 12 q-16 6 -34 2 q22 12 12 24 q-26 -14 -50 -18 z"/>
  </path>
  <path d="M338 176 q14 6 16 16 q-12 2 -20 -6 z" fill="{SCARF}"/>

  <!-- 车铃 -->
  <circle cx="452" cy="296" r="4" fill="#cbd4e2" opacity="0.9"/>

  <!-- 萤火虫 / 光点 -->
  <g fill="#ffe9a0">
    <circle cx="96" cy="330" r="2.2" opacity="0.85"><animate attributeName="opacity" values="0.85;0.15;0.85" dur="3.2s" repeatCount="indefinite"/></circle>
    <circle cx="150" cy="372" r="1.8" opacity="0.7"><animate attributeName="opacity" values="0.7;0.1;0.7" dur="4.1s" repeatCount="indefinite"/></circle>
    <circle cx="560" cy="360" r="2.0" opacity="0.8"><animate attributeName="opacity" values="0.8;0.1;0.8" dur="2.7s" repeatCount="indefinite"/></circle>
    <circle cx="612" cy="420" r="1.6" opacity="0.6"><animate attributeName="opacity" values="0.6;0.1;0.6" dur="3.9s" repeatCount="indefinite"/></circle>
  </g>

  <!-- 签名 -->
  <text x="24" y="458" font-size="12" fill="#6f7c96" letter-spacing="3">NIGHT RIDE</text>
  <text x="24" y="474" font-size="9" fill="#4d586e" letter-spacing="2">pelican &amp; bicycle · vector</text>
</svg>
'''

out = Path(__file__).with_suffix(".svg")
out.write_text(svg, encoding="utf-8")
print(f"written: {out}  ({out.stat().st_size} bytes)")