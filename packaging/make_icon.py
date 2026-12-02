"""Writes packaging/app.ico from the same drawing the tray uses."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from dubbersync.tray import make_image

img = make_image(256)
out = Path(__file__).resolve().parent / "app.ico"
img.save(out, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("wrote", out)
