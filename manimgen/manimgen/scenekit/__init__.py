"""Layout kit that generated vertical Shorts build on (see ``shorts.py``)."""

import os

from manimgen.scenekit import shorts
from manimgen.scenekit.shorts import ShortScene

# Set by the render host (render_command) when this run burns captions into the
# Short: the strip at y -1.4..-2.0 is then kept free for them. shorts.py cannot
# read the environment itself (it is held to the scene safety gate), so the
# package moves its band constants here, before any scene uses them.
CAPTION_BAND_ENV = "MANIMGEN_CAPTION_BAND"
if os.environ.get(CAPTION_BAND_ENV) == "1":
    shorts.DIAGRAM_BAND = shorts.reserved_band(shorts.DIAGRAM_BAND)
    shorts.LABEL_AREA = shorts.reserved_band(shorts.LABEL_AREA)

__all__ = ["ShortScene"]
