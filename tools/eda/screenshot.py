import sys
from PIL import ImageGrab
out = sys.argv[1] if len(sys.argv) > 1 else "shot.png"
if len(sys.argv) >= 6:
    x, y, x2, y2 = map(int, sys.argv[2:6])
    img = ImageGrab.grab(bbox=(x, y, x2, y2))
else:
    img = ImageGrab.grab()
img.save(out)
print("saved", out, img.size)
