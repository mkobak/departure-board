"""Stand-in for rgbmatrix (hzeller) in tests: keeps the frame on screen and the brightness."""
class RGBMatrixOptions:
    def __init__(self): pass
class _Canvas:
    def __init__(self): self.px = {}
    def Fill(self, r, g, b): self.px = {}
    def SetPixel(self, x, y, r, g, b): self.px[(x, y)] = (r, g, b)
    def Clear(self): self.px = {}
class RGBMatrix:
    last = None
    def __init__(self, options=None):
        self.brightness = getattr(options, 'brightness', 100); self.pwmBits = 11
        self.width, self.height = 128, 64; RGBMatrix.last = self; self.shown = None
    def CreateFrameCanvas(self): return _Canvas()
    def SwapOnVSync(self, c): self.shown = c; return _Canvas()
    def Clear(self): pass
