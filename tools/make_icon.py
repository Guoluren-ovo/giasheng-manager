# 生成 伽声管家 图标 assets/icon.ico（耳机造型，深色底 + 青绿渐变）
import math
import os
from PIL import Image, ImageDraw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "assets")
os.makedirs(OUT, exist_ok=True)

S = 512
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

# 圆角方形底 + 垂直渐变
bg = Image.new("RGBA", (S, S), (0, 0, 0, 0))
bd = ImageDraw.Draw(bg)
for y in range(S):
    t = y / S
    r = int(14 + 18 * t)
    g = int(22 + 44 * t)
    b = int(32 + 52 * t)
    bd.line([(0, y), (S, y)], fill=(r, g, b, 255))
mask = Image.new("L", (S, S), 0)
md = ImageDraw.Draw(mask)
md.rounded_rectangle([0, 0, S, S], radius=112, fill=255)
img.paste(bg, (0, 0), mask)

d = ImageDraw.Draw(img)
# 光晕
glow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
gd = ImageDraw.Draw(glow)
for i in range(180, 0, -4):
    a = int(60 * (1 - i / 180))
    gd.ellipse([S // 2 - i, 80 - i // 2, S // 2 + i, 200 + i], fill=(124, 245, 200, a))
img = Image.alpha_composite(img, glow)
d = ImageDraw.Draw(img)

accent = (124, 245, 200, 255)
accent2 = (158, 240, 26, 255)

# 头梁弧
d.arc([108, 84, 404, 380], start=180, end=360, fill=accent, width=44)
# 左右耳罩
d.rounded_rectangle([86, 228, 170, 410], radius=40, fill=accent)
d.rounded_rectangle([342, 228, 426, 410], radius=40, fill=accent)
# 耳罩高光内条
d.rounded_rectangle([102, 256, 132, 384], radius=15, fill=(11, 15, 20, 140))
d.rounded_rectangle([380, 256, 410, 384], radius=15, fill=(11, 15, 20, 140))
# 底部声波点
for i, (cx, cy, rr) in enumerate([(220, 440, 14), (256, 440, 20), (292, 440, 14)]):
    d.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], fill=accent2)

sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]
ico_path = os.path.join(OUT, "icon.ico")
img.save(ico_path, format="ICO", sizes=sizes)
img.resize((512, 512), Image.LANCZOS).save(os.path.join(OUT, "icon.png"))
print("icon saved:", ico_path)