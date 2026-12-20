"""Stand-in for rotary_encoder.RotaryEncoder in tests: the test presses, releases and turns it."""
import time
class RotaryEncoder:
    inst = None
    def __init__(self, on_rotate=None, on_button=None, **kw):
        self.on_rotate, self.on_button, self.down = on_rotate, on_button, False
        RotaryEncoder.inst = self
    def start(self): pass
    def stop(self): pass
    def is_button_down(self): return self.down
    def press(self): self.down = True; self.on_button()
    def release(self): self.down = False
    def click(self, hold=0.08): self.press(); time.sleep(hold); self.release()
    def turn(self, d): self.on_rotate(d)
