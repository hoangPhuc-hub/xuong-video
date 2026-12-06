"""Backend giả cho kiểm thử: đọc prompt, trả một kế hoạch JSON cố định."""
import json
import sys
from pathlib import Path

if len(sys.argv) > 1:
    Path(sys.argv[1]).read_text(encoding="utf-8")

print(json.dumps({'status':'done','summary':'Đổi màu từ khóa','changes':['subtitles.highlight_color'],'settings':{'subtitles':{'highlight_color':'&H0000AA00'}},'scenes':[]}, ensure_ascii=False))
