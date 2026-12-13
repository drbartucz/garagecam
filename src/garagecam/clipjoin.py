"""Join motion clip parts into one MP4 without re-encoding (PyAV remux).

A motion alert's clip is recorded in two parts: the first FIRST_CLIP_SEC seconds
(sent as soon as they're done) and the rest. When the motion ends the parts are
copied packet by packet into one file, with the timestamps of each later part
moved to follow the earlier one. That is a file copy's worth of work, not an
encode, so it is light on the Pi.
"""

from __future__ import annotations

import logging
import os
from fractions import Fraction
from pathlib import Path

log = logging.getLogger(__name__)


def join_clips(parts: list[Path], out_path: Path) -> Path:
    """Write the video of parts, in order, to out_path. Raises on failure and then
    leaves out_path untouched."""
    import av

    parts = [Path(p) for p in parts]
    out_path = Path(out_path)
    tmp = out_path.with_name(out_path.stem + ".joining" + out_path.suffix)
    with av.open(str(parts[0])) as first:
        template = first.streams.video[0]
        base_tb = template.time_base
        out = av.open(str(tmp), "w", format="mp4")
        try:
            if hasattr(out, "add_stream_from_template"):  # PyAV 14+
                ost = out.add_stream_from_template(template)
            else:
                ost = out.add_stream(template=template)
            next_start = 0  # in base_tb
            for part in parts:
                with av.open(str(part)) as inp:
                    ist = inp.streams.video[0]
                    scale = Fraction(ist.time_base) / Fraction(base_tb)
                    frame_len = _frame_len(ist, base_tb)
                    shift = None
                    end = next_start
                    for pkt in inp.demux(ist):
                        if pkt.dts is None and pkt.pts is None:
                            continue  # the empty packet at the end of a stream
                        pts = round((pkt.pts if pkt.pts is not None else pkt.dts) * scale)
                        dts = round((pkt.dts if pkt.dts is not None else pkt.pts) * scale)
                        if shift is None:
                            shift = next_start - min(pts, dts)
                        pkt.pts, pkt.dts = pts + shift, dts + shift
                        pkt.time_base = base_tb
                        dur = round(pkt.duration * scale) if pkt.duration else frame_len
                        end = max(end, pkt.pts + dur)
                        pkt.stream = ost
                        out.mux(pkt)
                    next_start = end
        finally:
            out.close()
    os.replace(tmp, out_path)
    return out_path


def _frame_len(stream, base_tb) -> int:
    rate = stream.average_rate or stream.guessed_rate or 15
    return max(1, round(1 / (Fraction(rate) * Fraction(base_tb))))
