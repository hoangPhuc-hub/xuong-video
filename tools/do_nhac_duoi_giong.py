import subprocess, sys, re, json, pathlib
from xuong.config import load
from xuong import paths
cfg=load(); ac=cfg.audio
slug=sys.argv[1]; gain=json.load(open(paths.video_dir(slug)/"audio/mix.json"))["levels"]["music_gain_db"]
ratio=float(sys.argv[3]) if len(sys.argv)>3 else ac.duck_ratio
thr=float(sys.argv[4]) if len(sys.argv)>4 else ac.duck_threshold
v=paths.video_dir(slug); tl=json.load(open(v/"audio/timeline.json")); T=tl["total_seconds"]+cfg.video.end_card_seconds
track=cfg.music_track_for(slug); mus=pathlib.Path("assets/music")/track.file
def lufs(args):
    p=subprocess.run([cfg.ffmpeg_bin,"-hide_banner"]+args+["-f","null","-"],capture_output=True,text=True)
    i=re.findall(r"I:\s+(-?[\d.]+)\s+LUFS",p.stderr); return float(i[-1]) if i else None
g=(f"[0:a]apad=whole_dur={T:.4f}[key];[1:a]silenceremove=start_periods=1:start_threshold=-45dB,atrim=0:{T:.4f},asetpts=PTS-STARTPTS,"
   f"volume={gain}dB,afade=t=in:st=0:d=1.0,afade=t=out:st={T-2.5:.4f}:d=2.5[mus];"
   f"[mus][key]sidechaincompress=threshold={thr}:ratio={ratio}:attack={ac.duck_attack_ms}:release={ac.duck_release_ms},atrim=0:{T-2.0:.3f},ebur128[o]")
voice=lufs(["-i",str(v/"audio/voice.wav"),"-af","ebur128"])
duck=lufs(["-i",str(v/"audio/voice.wav"),"-t",f"{T+20:.0f}","-i",str(mus),"-filter_complex",g,"-map","[o]"])
raw=lufs(["-t",f"{T+20:.0f}","-i",str(mus),"-af",f"silenceremove=start_periods=1:start_threshold=-45dB,atrim=0:{T-2:.3f},ebur128"])
print(slug, track.title, "| voice",voice,"| music raw first %ds"%(T-2),raw,"| ducked",duck,"| voice-music",round(voice-duck,1) if duck else None, f"(gain {gain} ratio {ratio} thr {thr})")
