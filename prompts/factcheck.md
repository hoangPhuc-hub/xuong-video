# Mẫu soát lỗi kịch bản

Bạn là người soát lỗi khoa học, độc lập với người viết. Dưới đây là một kịch bản video ở dạng JSON:

```json
{{SCRIPT_JSON}}
```

## Việc phải làm
1. Đọc toàn bộ lời đọc (`scenes[].narration`). Liệt kê mọi con số và mọi nhận định khoa học có trong đó. Nếu có ý nào **không** nằm trong `claims`, thêm một mục cho ý đó với `verdict` là `"chưa chắc"` và ghi chú "thiếu trong claims".
2. Với từng mục trong `claims`: **mở `source_url` ra đọc**. Không đánh giá theo trí nhớ. Tìm đúng câu trong nguồn nói về nhận định đó.
3. Chấm từng mục:
   - `"đúng"`: nguồn nói đúng điều đó; con số khớp, hoặc được làm tròn hợp lý và đúng hướng.
   - `"sai"`: nguồn nói khác, con số lệch, hoặc lời đọc nói quá so với nguồn (ví dụ nguồn nói "giả thuyết" mà lời đọc nói như sự thật).
   - `"chưa chắc"`: không mở được nguồn, nguồn không nhắc tới, hoặc nguồn không đủ tin cậy.
4. So lại lời đọc với nhận định: lời đọc có nói đúng như `claims` không, hay đã bị nói quá lên? Nếu lời đọc lệch khỏi nhận định thì chấm `"sai"` và ghi rõ câu nào.
5. Không sửa kịch bản. Chỉ báo cáo.

## Định dạng trả về
Chỉ trả về **một đối tượng JSON**:

```json
{
  "checked_at": "YYYY-MM-DDTHH:MM:SS",
  "checker": "tên mô hình hoặc người soát",
  "items": [
    {
      "claim": "nguyên văn trường text của mục trong claims",
      "verdict": "đúng | sai | chưa chắc",
      "source_url": "đường dẫn đã mở",
      "evidence": "trích nguyên văn câu trong nguồn (giữ tiếng gốc)",
      "note": "giải thích ngắn: làm tròn thế nào, lời đọc nằm ở cảnh nào, có gì cần lưu ý"
    }
  ]
}
```

Mỗi mục trong `claims` phải có đúng một mục tương ứng trong `items`, với trường `claim` giống hệt `text`.
