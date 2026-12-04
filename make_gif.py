from PIL import Image, ImageDraw, ImageFont
import os

WIDTH, HEIGHT = 800, 600
TEXT = "トイ神の集い"
COLORS = [(220, 30, 30), (30, 60, 200), (255, 255, 255)]
TEXT_COLORS = [(255, 255, 255), (255, 255, 255), (0, 0, 0)]
FRAME_DURATION = 30          # 1フレームの表示時間(ms)。小さいほど速い（実用下限 20〜30）
BLINK_CYCLES = 3             # 色パターンの繰り返し回数。増やすと長く点滅する

def get_font(size):
    try:
        font_paths = [
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.otf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.otf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.otf",
            "/tmp/NotoSansCJK-Bold.otf",
        ]
        for path in font_paths:
            if not os.path.exists(path):
                continue
            try:
                if path.endswith(".ttc"):
                    return ImageFont.truetype(path, size=size, index=0)
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
        print("[make_gif] ⚠️ フォントなし → 代替フォント")
        return ImageFont.load_default()
    except Exception as e:
        print(f"[make_gif] ⚠️ フォントエラー: {e}")
        return ImageFont.load_default()

# ✅ 絶対パス：「このファイル自身がある場所」に出力
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
out_path = os.path.join(BASE_DIR, "toykami.gif")

print(f"[make_gif] 📁 自身の場所: {BASE_DIR}")
print(f"[make_gif] 📁 出力先: {out_path}")

frames = []
font = get_font(110)

for bg, fg in list(zip(COLORS, TEXT_COLORS)) * BLINK_CYCLES:
    img = Image.new("RGB", (WIDTH, HEIGHT), color=bg)
    draw = ImageDraw.Draw(img)
    bbox = draw.textbbox((0, 0), TEXT, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    x = (WIDTH - text_w) / 2 - bbox[0]
    y = (HEIGHT - text_h) / 2 - bbox[1]
    draw.text((x + 4, y + 4), TEXT, font=font, fill=(0, 0, 0, 80))
    draw.text((x, y), TEXT, font=font, fill=fg)
    frames.append(img)

try:
    frames[0].save(
        out_path,
        save_all=True,
        append_images=frames[1:],
        loop=0,
        duration=FRAME_DURATION,
        optimize=False,
        disposal=2,
    )
    print(f"[make_gif] ✅ GIF生成成功: {out_path}")
    print(f"[make_gif] ✅ フレーム数: {len(frames)} / 1フレーム {FRAME_DURATION}ms")
    print(f"[make_gif] ✅ 存在確認: {os.path.exists(out_path)}")
    print(f"[make_gif] ✅ ファイルサイズ: {os.path.getsize(out_path)} bytes")
except Exception as e:
    print(f"[make_gif] ❌ 保存エラー: {type(e).__name__}: {e}")