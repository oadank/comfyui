import os, sys
sys.path.insert(0, os.path.dirname(__file__))
import drama_pipeline as P

OUT = P.OUT
clips = [os.path.join(OUT, f"shot{i}.mp4") for i in (1, 2, 3)]
vos   = [os.path.join(OUT, f"vo{i}.mp3") for i in (1, 2, 3)]
srts  = [os.path.join(OUT, f"shot{i}.srt") for i in (1, 2, 3)]
final = os.path.join(OUT, "final.mp4")
P.assemble(clips, vos, srts, final)
print("DONE", final, P.probe_duration(final))
